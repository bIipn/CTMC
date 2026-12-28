"""research/flow_replay.py: the bot's own "follow the buyers" loop over the past. Offline, on a small made-up market."""
from __future__ import annotations

import asyncio
import contextlib
import copy
import csv
import gzip
import importlib.util
import io
import json
import math
import random
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from ctmc.perps.config import PERPS_DEFAULTS

ROOT = Path(__file__).resolve().parent.parent
D0 = 20_000                                  # the first day of the made-up market, days since 1970
FEE = PERPS_DEFAULTS["costs"]["taker_fee"]


def _script():
    spec = importlib.util.spec_from_file_location("flow_replay", ROOT / "research" / "flow_replay.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod          # dataclasses look their module up there
    spec.loader.exec_module(mod)
    return mod


fr = _script()


def settings(**flow):
    pcfg = copy.deepcopy(PERPS_DEFAULTS)
    pcfg["flow"] |= {"enabled": True, "longs": 3, "shorts": 3, "gross": 0.6} | flow          # $250 a trade
    return pcfg


def rows(days: int, share, price=lambda hour: 10.0, usd: float = 1e6, high=None, low=None, first: int = D0 * 24):
    """Hourly candles (hour, open, high, low, close, dollars traded, dollars aggressive buyers spent). The price moves
    a hundredth of a percent back and forth, so that every coin has the same volatility."""
    part = share if callable(share) else lambda hour: share
    out = []
    for i in range(days * 24):
        o, c = price(i) * (1 + (i % 2) * 1e-4), price(i + 1) * (1 + ((i + 1) % 2) * 1e-4)
        top, bottom = (high and high(i)) or max(o, c), (low and low(i)) or min(o, c)
        out.append((first + i, o, top, bottom, c, usd, usd * part(i)))
    return out


def market(days: int, coins: int = 40, **special) -> dict:
    """C00 is sold hardest and C39 bought hardest; `special` gives a coin other candles."""
    return {f"C{i:02}": fr.coin(special.get(f"C{i:02}") or rows(days, 0.40 + i / 200)) for i in range(coins)}


def run(coins, first: int, last: int, pcfg=None, slip: float = 0.0, **kw):
    venue = fr.Past(coins, slip=lambda coin, day: slip, **kw)
    return asyncio.run(fr.replay(venue, pcfg or settings(), D0 + first, D0 + last))


# --- the data --------------------------------------------------------------------------------------


def test_an_hour_without_a_trade_is_flat_and_a_week_without_one_is_no_market():
    seen = rows(20, 0.5, price=lambda h: 10.0 + h)
    kept = [r for r in seen if r[0] != D0 * 24 + 5]                                       # one hour without a trade
    later = rows(20, 0.5, price=lambda h: 99.0, first=(D0 + 60) * 24)                     # listed again 40 days later
    c = fr.coin(kept + later)
    assert c.close(D0 * 24 + 5) == c.close(D0 * 24 + 4) == c.high[5] == c.low[5]
    assert c.listed(D0 * 24) and c.listed((D0 + 20) * 24 - 1) and not c.listed((D0 + 20) * 24)
    assert c.close((D0 + 30) * 24) == seen[-1][4]                                         # its last price stays known
    assert c.listed((D0 + 60) * 24) and not c.listed((D0 + 80) * 24) and not c.listed(D0 * 24 - 1)
    assert [day.day for day in c.days] == [*range(D0, D0 + 20), *range(D0 + 60, D0 + 80)]
    assert c.days[0].usd == 23e6 and c.days[1].bought == pytest.approx(12e6)


def test_funding_not_published_yet_is_worked_out_from_the_premium_as_binance_does():
    hours = {h: 0.001 for h in range(100, 108)}
    assert fr.estimate(hours, 8, 100, 109) == {104: pytest.approx(0.0005), 108 - 108 % 8: pytest.approx(0.0005)}
    flat = {h: 0.0 for h in range(96, 112)}
    assert fr.estimate(flat, 8, 100, 112) == {104: pytest.approx(0.0001)}                 # the interest alone
    assert fr.estimate(flat, 4, 100, 112) == {100: pytest.approx(0.00005), 104: pytest.approx(0.00005),
                                              108: pytest.approx(0.00005)}
    rising = {96 + i: i / 1000 for i in range(8)}                                         # later hours weigh more
    mean = sum((i + 1) * i / 1000 for i in range(8)) / 36
    assert fr.estimate(rising, 8, 104, 105) == {104: pytest.approx(mean - 0.0005)}
    assert fr.estimate({}, 8, 100, 112) == {}


# --- the venue of the past --------------------------------------------------------------------------


def test_the_venue_knows_nothing_that_has_not_happened():
    coins = market(100, C05=rows(100, 0.5, price=lambda h: 10.0 + h))
    coins["C05"].funding.update({(D0 + 70) * 24 + h: 0.001 for h in range(0, 48, 8)})
    coins["C05"].day_funding.update({D0 + d: d / 1e6 for d in range(60, 80) if d != 66})
    venue = fr.Past(coins, slip=lambda coin, day: 0.001)
    venue.at((D0 + 70) * 24 + 9)                                                          # 9:00 on day 70
    now = venue.clock()
    markets = asyncio.run(venue.markets())
    assert markets["C05"].mark == pytest.approx(10.0 + 70 * 24 + 9, rel=1e-3) and not markets["C05"].delisted
    assert markets["C05"].day_usd == 24e6
    book = asyncio.run(venue.book("C05"))
    assert book.asks[0][0] / markets["C05"].mark == pytest.approx(1.001)
    assert book.bids[0][0] / markets["C05"].mark == pytest.approx(0.999)
    paid = asyncio.run(venue.funding_history("C05", now - 3 * 86400, now + 86400))
    assert [t for t, _, _ in paid] == [(D0 + 70) * 86400, (D0 + 70) * 86400 + 8 * 3600]
    bars = asyncio.run(venue.candles("C05", "1h", (D0 + 69) * 86400, (D0 + 70) * 86400))
    assert bars[-1].c == coins["C05"].days[69].close
    asyncio.run(venue.files.update(coins, D0 + 69, 60))
    assert {known[-1].day for known in venue.files.days().values()} == {D0 + 69}
    assert min(known[0].day for known in venue.files.days().values()) == D0
    assert asyncio.run(venue.files.read_funding(["C05", "C06"], D0 + 69)) == set()        # nothing is waited for
    assert venue.files.funding == {"C05": {D0 + d: d / 1e6 for d in (63, 64, 65, 67, 68, 69)}, "C06": {}}


def test_what_comes_later_changes_nothing_before_it():
    dice = random.Random(5)
    walks, paid = {}, {}
    for i in range(40):
        path = [10.0]
        for _ in range(100 * 24 + 1):
            path.append(path[-1] * math.exp(dice.gauss(0, 0.01)))
        shares = [0.45 + dice.random() / 10 for _ in range(100)]
        walks[f"C{i:02}"] = rows(100, lambda hour, by_day=shares: by_day[hour // 24], price=path.__getitem__)
        paid[f"C{i:02}"] = {D0 + d: dice.gauss(1e-4, 1e-4) for d in range(100)}
    whole = run({name: fr.coin(r, None, paid[name]) for name, r in walks.items()}, 61, 90, slip=0.001)
    cut = run({name: fr.coin([x for x in r if x[0] < (D0 + 91) * 24], None,
                             {d: rate for d, rate in paid[name].items() if d < D0 + 90})
               for name, r in walks.items()}, 61, 90, slip=0.001)
    assert whole.equity == cut.equity and whole.worst == cut.worst and len(whole.equity) == 30 * 24 - 15
    assert whole.trades == cut.trades and whole.open == cut.open and len(whole.trades) > 10
    without = run({name: fr.coin(r) for name, r in walks.items()}, 61, 90, slip=0.001)
    assert without.rankings != whole.rankings                                             # it does look at the funding


# --- the replay --------------------------------------------------------------------------------------


def test_it_holds_the_most_bought_long_and_the_most_sold_short():
    up = lambda h: 10.0 if h < 65 * 24 + 1 else 15.0                                       # noqa: E731
    r = run(market(70, C39=rows(70, 0.595, price=up)), 61, 68, slip=0.001)
    assert {(p.symbol, p.side) for p in r.open} == {("C37", "long"), ("C38", "long"), ("C39", "long"),
                                                    ("C00", "short"), ("C01", "short"), ("C02", "short")}
    assert {p.opened_at for p in r.open} == {(D0 + 61) * 86400 + 15 * 3600 + fr.LOOK_S}
    costs = 6 * 250 * (FEE + 0.001)
    until_the_jump = (65 - 61) * 24 - 15                                                  # hours from the first trade
    assert r.equity[until_the_jump - 1] == pytest.approx(2500 - costs, abs=0.6)
    assert r.equity[until_the_jump] == pytest.approx(2500 - costs + 125, abs=0.6)         # half of C39's $250
    assert r.equity[-1] == pytest.approx(2500 - costs + 125, abs=0.6)
    assert r.hours[0] == (D0 + 61) * 24 + 15 and r.hours[-1] == (D0 + 68) * 24 + 23


def test_a_squeezed_short_is_cut_at_the_price_where_it_got_too_large():
    spike = (64 * 24 + 7)
    squeezed = rows(70, 0.40, high=lambda h: 55.0 if h == spike else None)
    r = run(market(70, C00=squeezed), 61, 68)
    cuts = [t for t in r.trades if t.reason == "cut_back"]
    assert [(t.symbol, t.side, t.partial) for t in cuts] == [("C00", "short", True), ("C00", "short", True)]
    # Its share is a tenth of the account: 25 coins at $10. At a price p they are worth 25p and the account is down to
    # 2,500 - 25 (p - 10), so they pass twice their share at p = 550 / 30 = 18.33; the fill is a shade above that.
    assert cuts[0].exit == pytest.approx(18.33 * 1.003, rel=0.002)
    assert cuts[0].closed_at == (D0 + 64) * 86400 + 7 * 3600 + 1800
    # 12.45 coins and an account of $2,290 are left: the same hour takes them past twice their share again at 33.7
    assert cuts[1].exit == pytest.approx(33.7 * 1.003, rel=0.005)
    # 6.2 coins at 55, the top of the hour: the worst moment is far under what the hour ends with
    hour = (64 - 61) * 24 - 15 + 7
    assert r.worst[hour] == pytest.approx(2098 - 6.2 * (55 - 33.8), rel=0.01)
    assert r.equity[hour] == pytest.approx(2098 + 6.2 * (33.8 - 10), rel=0.01)
    assert r.worst[hour - 1] == pytest.approx(r.equity[hour - 1], abs=1.0)


def test_a_shorts_profit_is_taken_where_its_coin_has_fallen_a_quarter():
    dip = 64 * 24 + 7
    r = run(market(75, C00=rows(75, 0.40, low=lambda h: 6.0 if h == dip else None)), 61, 74)
    [taken] = r.trades
    assert (taken.symbol, taken.side, taken.partial, taken.reason) == ("C00", "short", False, "take_profit")
    assert taken.exit == pytest.approx(7.5 * 1.003, rel=1e-3)                             # a shade worse than there
    assert taken.closed_at == (D0 + 64) * 86400 + 7 * 3600 + 1800
    shorts = {p.symbol: int(p.opened_at // 86400) - D0 for p in r.open if p.side == "short"}
    assert shorts == {"C01": 61, "C02": 61, "C03": 64}                                    # the next one took its place


def test_a_short_whose_coin_starts_the_hour_lower_still_is_taken_there():
    dip, first = 64 * 24 + 7, D0 * 24
    gap = [(h, 6.0, 6.2, 5.9, 6.1, usd, part) if h == first + dip else (h, o, top, low, c, usd, part)
           for h, o, top, low, c, usd, part in rows(75, 0.40)]
    [taken] = run(market(75, C00=gap), 61, 68).trades
    assert taken.exit == pytest.approx(6.0 * 1.003)


def test_the_report_counts_the_shorts_taken():
    dip = 64 * 24 + 7
    r = run(market(75, C00=rows(75, 0.40, low=lambda h: 6.0 if h == dip else None)), 61, 74)
    assert fr.about_trades(r)["taken"] == 1
    assert "1 short taken at its target" in fr.report("A made-up market", r)


def test_a_coin_that_dies_is_closed_at_its_last_price():
    r = run(market(70, C39=rows(65, 0.595)), 61, 68)
    gone = [t for t in r.trades if t.symbol == "C39"]
    assert [t.reason for t in gone] == ["delisted"] and gone[0].exit == pytest.approx(10.0, rel=1e-3)
    assert "C36" in {p.symbol for p in r.open}                                            # the next one takes its place


def test_funding_is_paid_when_it_was_charged():
    coins = market(70)
    for c in coins.values():
        c.funding[(D0 + 61) * 24 + 8] = 0.05                                              # before the first trade
    coins["C39"].funding[(D0 + 63) * 24 + 8] = 0.01
    coins["C00"].funding[(D0 + 63) * 24 + 8] = 0.01
    r = run(coins, 61, 63)
    paid = {p.symbol: p.funding_paid for p in r.open}
    assert paid["C39"] == pytest.approx(2.5, rel=0.01) and paid["C00"] == pytest.approx(-2.5, rel=0.01)
    assert paid["C38"] == 0


# --- Hyperliquid's own list -------------------------------------------------------------------------


def _hyperliquid(folder: Path, days: dict, delisted=(), funding: dict | None = None) -> Path:
    """The files research/hl_history.py saves. `days`: coin -> (first day, last day, price, dollars a day)."""
    folder.mkdir()
    (folder / "coins.json").write_text(json.dumps([{"coin": c, "delisted": c in delisted, "max_leverage": 5}
                                                   for c in days]))
    iso = lambda d: fr.iso(D0 + d)                                                        # noqa: E731
    with gzip.open(folder / "candles.csv.gz", "wt", newline="") as f:
        out = csv.writer(f)
        out.writerow(["coin", "day", "open", "high", "low", "close", "volume", "trades"])
        for c, (a, b, px, usd) in days.items():
            out.writerows([c, iso(d), px, px, px, px, usd / px, 5] for d in range(a, b + 1))
    if funding is not None:
        with gzip.open(folder / "funding.csv.gz", "wt", newline="") as f:
            out = csv.writer(f)
            out.writerow(["coin", "day", "funding", "hours"])
            out.writerows([c, iso(d), rate, 24] for (c, d), rate in funding.items())
    return folder


def test_only_what_hyperliquid_listed_and_traded_that_day_takes_part(tmp_path):
    coins = market(80)
    listed = {name: (0, 79, 10.0, 1e6) for name in coins}
    listed["C39"] = (66, 79, 10.0, 1e6)                    # not there yet on the first day
    listed["C38"] = (0, 79, 10.0, 9e4)                     # hardly traded there
    listed["C37"] = (0, 63, 10.0, 1e6)                     # delisted on the way
    listed["C36"] = (0, 79, 20.0, 1e6)                     # another coin of that name
    folder = _hyperliquid(tmp_path / "hl", listed, delisted=("C37",))
    r = run(coins, 61, 78, hyperliquid=fr.hyperliquid(folder), pcfg=settings(longs=4, gross=0.7))
    opened = {(p.symbol, int(p.opened_at // 86400) - D0) for p in r.open if p.side == "long"}
    gone = [(t.symbol, t.reason, int(t.closed_at // 86400) - D0) for t in r.trades]
    assert gone == [("C37", "delisted", 64)]
    assert opened == {("C35", 61), ("C34", 61), ("C33", 64), ("C39", 67)}
    assert {p.meta["max_leverage"] for p in r.open} == {5.0}


def test_binances_funding_ranks_and_hyperliquids_own_is_paid_by_the_hour(tmp_path):
    coins = market(80)
    for name, c in coins.items():
        c.day_funding.update({D0 + d: -0.001 if name == "C20" else 0.0001 for d in range(50, 80)})
    listed = {name: (0, 79, 10.0, 1e6) for name in coins}
    # C20 and C10 are in the middle by their buyers. On Hyperliquid the shorts of both pay the longs dearly, a
    # hundredth an hour, on Binance only those of C20
    funding = {(name, d): (-0.24 if name in ("C20", "C10") else 0.0) for name in coins for d in range(50, 80)}
    folder = _hyperliquid(tmp_path / "hl", listed, funding=funding)
    r = run(coins, 61, 63, hyperliquid=fr.hyperliquid(folder))
    assert r.rankings[D0 + 60]["C20"] == 1.0                                              # lifted by its funding alone
    assert r.rankings[D0 + 60]["C10"] < 0.4
    held = {p.symbol: p for p in r.open if p.side == "long"}
    assert set(held) == {"C20", "C39", "C38"}
    hours = (63 - 61) * 24 + 23 - 15
    assert held["C20"].funding_paid == pytest.approx(-0.01 * 250 * hours, rel=0.001) and held["C39"].funding_paid == 0


def test_binances_funding_stands_in_where_hyperliquids_was_not_read(tmp_path):
    coins = market(80)
    for name in ("C38", "C39"):
        coins[name].funding.update({(D0 + d) * 24 + h: 0.001 for d in range(80) for h in (0, 8, 16)})
    listed = {name: (0, 79, 10.0, 1e6) for name in coins}
    folder = _hyperliquid(tmp_path / "hl", listed, funding={("C39", 70): 0.24})           # one day of one coin
    venue = fr.Past(coins, slip=lambda coin, day: 0.0, hyperliquid=fr.hyperliquid(folder))
    venue.at((D0 + 72) * 24)
    ask = lambda name, d: [rate for _, rate, _ in asyncio.run(venue.funding_history(    # noqa: E731
        name, (D0 + d) * 86400, (D0 + d + 1) * 86400))]
    assert ask("C39", 69) == [0.001] * 3 and ask("C39", 70) == [pytest.approx(0.01)] * 24
    assert ask("C38", 70) == [0.001] * 3
    assert venue.own_funding(D0, D0 + 79) == pytest.approx(1 / (40 * 80))


def test_the_share_of_real_funding_counts_the_days_of_the_replay_on_which_a_coin_was_traded(tmp_path):
    coins = market(80)
    listed = {"C39": (0, 59, 10.0, 1e6), "C38": (0, 79, 10.0, 0.0)}                      # C38 has prices, no trades
    funding = {("C39", d): 0.0 for d in range(20, 80)}                                    # charged on after its end
    funding |= {("C38", d): 0.0 for d in range(80)}
    folder = _hyperliquid(tmp_path / "hl", listed, delisted=("C39",), funding=funding)
    venue = fr.Past(coins, slip=lambda coin, day: 0.0, hyperliquid=fr.hyperliquid(folder))
    assert venue.own_funding(D0, D0 + 79) == pytest.approx(40 / 60)
    assert venue.own_funding(D0 + 20, D0 + 79) == 1.0


# --- the report ---------------------------------------------------------------------------------------


def test_the_numbers_of_a_made_up_account():
    first = fr.day_of("2024-12-01")
    equity, worst, value = [], [], 1000.0                                                 # December and January
    for i in range(62):
        for h in range(24):
            if h == 12:
                value = {10: 1100.0, 20: 880.0, 40: 1760.0}.get(i, value)
            equity.append(value)
            worst.append(value * (0.5 if (i, h) == (25, 3) else 1.0))
    n = fr.numbers(first * 24, equity, worst, 1000.0)
    assert n["times"] == pytest.approx(1.76)
    assert n["years"] == {"2024": pytest.approx(0.88), "2025": pytest.approx(2.0)}
    assert n["fall"] == pytest.approx(1 - 440 / 1100) and n["worst_day"] == pytest.approx(-0.2)
    assert n["worst_month"] == pytest.approx(-0.12) and n["months_up"] == pytest.approx(0.5)
    assert n["days_up"] == pytest.approx(2 / 62)
    assert n["under_high"] == 30                                                          # December 11 to January 10
    assert (n["first"], n["last"]) == ("2024-12-01", "2025-01-31") and n["months"] == {}


def test_paper_money_that_came_in_is_no_growth():
    first = fr.day_of("2025-01-01") * 24
    equity = [1000.0] * 24 + [900.0] * 12 + [2400.0] * 12 + [3000.0] * 24                 # $1,500 came in on day two
    n = fr.numbers(first, equity, equity, 1000.0, {first + 36: 1500.0})
    assert n["times"] == pytest.approx(0.9 * 1.25) and n["years"] == {"2025": pytest.approx(0.9 * 1.25)}
    assert n["worst_day"] == pytest.approx(-0.1) and n["fall"] == pytest.approx(0.1)
    plain = fr.numbers(first, equity, equity, 1000.0)
    assert plain["times"] == pytest.approx(3.0)


def test_a_replay_tells_new_paper_money_apart():
    down = lambda h: 10.0 if h < 65 * 24 + 1 else 5.0                                      # noqa: E731
    fallen = {f"C{i}": rows(75, 0.40 + i / 200, price=down) for i in (37, 38, 39)}
    r = run(market(75, **fallen), 61, 70, pcfg=settings(gross=2.7))                        # $1,125 a trade
    assert [usd for _, usd in r.refills] == [2500.0]
    assert r.equity[-1] == pytest.approx(5000 - 3 * 562.5, rel=0.01)
    text = fr.report("A made-up market", r)
    assert "$5,000 became" in text and "| Paper top-ups | 1 |" in text
    assert "| Growth | **x0.3" in text


def test_the_last_months_are_counted_from_the_same_date():
    first = fr.day_of("2023-01-01")
    end = fr.day_of("2025-06-30")
    jump = fr.day_of("2024-06-30") + 1                                                    # it doubles that day
    equity = [1.0 if d < jump else 2.0 for d in range(first, end + 1) for _ in range(24)]
    n = fr.numbers(first * 24, equity, equity, 1.0)
    assert n["months"] == {12: pytest.approx(2.0), 18: pytest.approx(2.0), 24: pytest.approx(2.0)}
    earlier = [1.0 if d < jump - 1 else 2.0 for d in range(first, end + 1) for _ in range(24)]
    assert fr.numbers(first * 24, earlier, earlier, 1.0)["months"][12] == pytest.approx(1.0)       # a day outside now


def test_the_report_sets_apart_the_months_nobody_had_looked_at():
    first, fresh = fr.day_of("2020-05-01") * 24, fr.day_of("2020-07-01") * 24
    hours = list(range(first, first + 92 * 24))                                           # to the end of July
    equity = [2500.0 if h < fresh - 700 else 3000.0 if h < fresh else 9000.0 for h in hours]
    worst = [value * (0.9 if h == fresh - 100 else 0.5 if h == fresh + 100 else 1.0) for h, value in zip(hours, equity)]
    r = fr.Replayed(2500.0, hours, equity, worst, [], [], {}, [], {}, [])
    text = fr.report("A made-up market", r)
    assert "| Growth | **x3.60** |" in text and "| Largest fall | 50%" in text
    assert "| Before July 2020, where nobody had looked | x1.20, largest fall 10% |" in text
    later = fr.Replayed(2500.0, [h + 31 * 24 * 12 for h in hours], equity, worst, [], [], {}, [], {}, [])
    assert "nobody had looked" not in fr.report("A made-up market", later)


def test_how_accounts_started_on_any_other_day_stood_some_time_later():
    worth = [100.0] * 8 + [110.0] * 7 + [55.0]                          # nine starts have a week after them
    hours = list(range(400_000 * 24, 400_016 * 24))
    equity = [value for value in worth for _ in range(24)]
    n = fr.numbers(hours[0], equity, equity, 100.0)
    assert n["starts"] == {"1 week": {"up": pytest.approx(7 / 9), "low": pytest.approx(-0.3),
                                      "high": pytest.approx(0.1), "worst": pytest.approx(-0.5)}}
    text = fr.report("A made-up market", fr.Replayed(100.0, hours, equity, equity, [], [], {}, [], {}, []))
    assert "| 1 week | 78% | -30% to +10% | -50% |" in text and "| 1 month |" not in text


def test_the_trades_are_told_whole_not_piece_by_piece():
    spike = (64 * 24 + 7)
    r = run(market(75, C00=rows(75, 0.40, high=lambda h: 55.0 if h == spike else None), C39=rows(66, 0.595)), 61, 70)
    t = fr.about_trades(r)
    assert t["closed"] == 1 and t["open"] == 6 and t["cuts"] == 2                         # C39 is the only whole one
    assert t["won"] == 0 and t["days_held"] == pytest.approx((66 * 24 - (61 * 24 + 15)) / 24, abs=0.01)
    assert t["fees"] == pytest.approx(sum(x.fees for x in r.trades) + sum(p.fees_paid for p in r.open))


def test_every_trade_is_measured_against_the_account_it_started_from():
    up = lambda h: 10.0 if h < 65 * 24 + 1 else 15.0                                       # noqa: E731
    coins = market(75, C39=rows(75, 0.595, price=up), C38=rows(66, 0.59))                 # C38 dies on the way
    coins["C39"].funding[(D0 + 63) * 24 + 8] = 0.01
    r = run(coins, 61, 70, slip=0.001)
    parts = fr.about_trades(r)["share"]
    assert parts["long"]["price"] == pytest.approx((125 - 4 * 0.25 - 0.25) / 2500, abs=1e-4)       # four buys, one sale
    assert parts["long"]["funding"] == pytest.approx(-2.5 / 2500, abs=1e-5)
    assert parts["short"]["fees"] == pytest.approx(-3 * 250 * FEE / 2500, abs=1e-5)
    assert 2500 * sum(sum(side.values()) for side in parts.values()) == pytest.approx(r.equity[-1] - 2500, abs=0.05)


def test_what_is_left_without_the_best_trades():
    r = run(market(70, C39=rows(70, 0.595, price=lambda h: 10.0 if h < 65 * 24 + 1 else 15.0)), 61, 68)
    assert fr.about_trades(r, best=1)["without_best"] == pytest.approx(-5 * 250 * FEE / 2500, abs=3e-5)
    assert fr.about_trades(r)["without_best"] == 0                                        # fewer than fifty trades


def test_what_a_replay_leaves_behind(tmp_path):
    r = run(market(75, C39=rows(66, 0.595)), 61, 70)
    fr.save(tmp_path / "out", "A made-up market", r)
    out = tmp_path / "out"
    report = (out / "report.md").read_text()
    assert report.startswith("# A made-up market\n") and "$2,500 became" in report
    days = list(csv.DictReader((out / "days.csv").open()))
    assert len(days) == 10 and float(days[-1]["equity"]) == pytest.approx(r.equity[-1], abs=0.01)
    with gzip.open(out / "trades.csv.gz", "rt") as f:
        assert [(t["coin"], t["why"]) for t in csv.DictReader(f)] == [("C39", "delisted")]
    assert json.loads((out / "numbers.json").read_text())["trades"]["open"] == 6
    assert json.loads((out / "last-ranking.json").read_text())["day"] == fr.iso(D0 + 69)
    assert (out / "account.png").read_bytes().startswith(b"\x89PNG")


# --- the archive ----------------------------------------------------------------------------------------


def _zip(name: str, lines: list[str]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr(name, "\n".join(lines) + "\n")
    return data.getvalue()


class Bucket:
    """The archive's storage: a listing in pages of two names, and the files."""

    def __init__(self, files: dict[str, bytes]):
        self.files, self.asked = files, []

    def __call__(self, url: str, params: dict | None = None) -> bytes | None:
        if params is None:
            self.asked.append(url.removeprefix(fr.BUCKET + "/"))
            return self.files.get(self.asked[-1])
        names = sorted({n[:n.index("/", len(params["prefix"])) + 1] if params.get("delimiter") else n
                        for n in self.files if n.startswith(params["prefix"])})
        names = [n for n in names if n > params.get("marker", "")]
        tag = "Prefix" if params.get("delimiter") else "Key"
        more = f"<IsTruncated>{'true' if len(names) > 2 else 'false'}</IsTruncated>"
        return ("<x>" + more + "".join(f"<{tag}>{n}</{tag}>" for n in names[:2]) + "</x>").encode()


def _candles(first_day: str, days: int) -> list[str]:
    t0 = fr.day_of(first_day) * 86400
    return [f"{(t0 + 3600 * i) * 1000},10,11,9,10.5,7,0,{100 + i},3,4,{40 + i},0" for i in range(24 * days)]


def test_the_archive_reads_whole_months_then_the_days_after_them(tmp_path):
    k, p, f = (f"data/futures/um/{x}" for x in ("monthly/klines/", "daily/klines/", "monthly/fundingRate/"))
    q = "data/futures/um/daily/premiumIndexKlines/"
    files = {f"{k}AAAUSDT/1h/AAAUSDT-1h-2026-{m}.zip": _zip("a.csv", [
        *["open_time,open"] * (m == "11"), *_candles(f"2026-{m}-01", n)])
        for m, n in (("09", 30), ("10", 31), ("11", 30))}
    files |= {f"{p}AAAUSDT/1h/AAAUSDT-1h-2026-{d}.zip": _zip("a.csv", _candles(f"2026-{d}", 1))
              for d in ("10-05", "11-30", "12-01", "12-02", "12-03")}
    files |= {f"{q}AAAUSDT/1h/AAAUSDT-1h-2026-{d}.zip": _zip("a.csv", [
        f"{(fr.day_of(f'2026-{d}') * 24 + h) * 3600000},0.002,0,0,0.002,0,0,0,0,0,0,0" for h in range(24)])
        for d in ("11-29", "11-30", "12-01", "12-02", "12-03")}
    minutes = lambda first, days, value: [                                                # noqa: E731
        f"{(fr.day_of(first) * 1440 + i) * 60000},{value},0,0,{value},0,0,0,0,0,0,0" for i in range(1440 * days)]
    files |= {f"{p.replace('klines', 'premiumIndexKlines')}AAAUSDT/1m/AAAUSDT-1m-2026-{d}.zip": _zip("a.csv", minutes(
        f"2026-{d}", 1, v)) for d, v in (("11-30", 9), ("12-01", 0.003), ("12-02", 0.0002), ("12-03", 9))}
    files |= {f"{k.replace('klines', 'premiumIndexKlines')}AAAUSDT/1m/AAAUSDT-1m-2026-{m}.zip": _zip("a.csv", [
        "open_time,open", *minutes(f"2026-{m}-01", n, v)]) for m, n, v in (("10", 31, 0.001), ("11", 30, -0.002))}
    paid = fr.day_of("2026-11-01") * 86400
    files[f"{f}AAAUSDT/AAAUSDT-fundingRate-2026-11.zip"] = _zip("f.csv", [
        "calc_time,funding_interval_hours,last_funding_rate",
        *(f"{(paid + 8 * 3600 * i) * 1000 + 3},8,0.0002" for i in range(90))])
    files[f"{k}AAAUSDC/1h/AAAUSDC-1h-2026-11.zip"] = b""
    files[f"{k}BBBUSDT/1h/BBBUSDT-1h-2026-11.zip"] = b""
    bucket = Bucket(files)
    archive = fr.Archive(tmp_path, fr.day_of("2026-12-02"), get=bucket)
    assert archive.names() == ["AAA", "BBB"]
    c = archive.coin("AAA")
    assert not any("daily/klines" in a and ("10-05" in a or "11-30" in a or "12-03" in a) for a in bucket.asked)
    assert (fr.iso(c.days[0].day), fr.iso(c.days[-1].day), len(c.days)) == ("2026-09-01", "2026-12-02", 93)
    assert c.days[-1].usd == sum(100 + i for i in range(24)) and c.days[-1].bought == sum(40 + i for i in range(24))
    first = fr.day_of("2026-12-01") * 24
    known = {h: r for h, r in c.funding.items() if h >= first - 24}
    assert known == {first - 24: 0.0002, first - 16: 0.0002, first - 8: 0.0002,
                     **{first + h: pytest.approx(0.0015) for h in range(0, 48, 8)}}       # December is worked out
    # what the bot ranks by is worked out from the premium by the minute, from its first file on
    assert not any("daily/premiumIndexKlines/AAAUSDT/1m" in a and ("11-30" in a or "12-03" in a) for a in bucket.asked)
    assert c.day_funding == pytest.approx({
        fr.day_of(day) + i: rate for day, days, rate in (("2026-10-01", 31, 0.0005), ("2026-11-01", 30, -0.0015),
                                                         ("2026-12-01", 1, 0.0025), ("2026-12-02", 1, 0.0001))
        for i in range(days)})
    asked = len(bucket.asked)
    again = fr.Archive(tmp_path, fr.day_of("2026-12-02"), get=bucket).coin("AAA")         # kept on disk
    assert len(bucket.asked) == asked and again.days == c.days and again.funding == c.funding
    assert again.day_funding == c.day_funding


def test_the_perps_are_read_by_a_process_a_core(tmp_path, monkeypatch):
    k = "data/futures/um/monthly/klines/"
    files = {f"{k}{name}USDT/1h/{name}USDT-1h-2026-11.zip": _zip("a.csv", _candles("2026-11-01", 30))
             for name in ("BBB", "AAA", "TSLA")} | {f"{k}CCCUSDT/1h/CCCUSDT-1h-2026-11.zip": b""}
    monkeypatch.setattr(fr, "_online", lambda: contextlib.nullcontext((Bucket(files), map)))
    monkeypatch.setattr(fr, "not_crypto", lambda: {"TSLA"})
    coins = fr.fetch(tmp_path, fr.day_of("2026-11-30"))
    assert list(coins) == ["AAA", "BBB"] and len(coins["BBB"].days) == 30                 # CCC never traded
    assert list(fr.fetch(tmp_path, fr.day_of("2026-11-30"), only={"BBB", "TSLA"})) == ["BBB"]


def test_an_archive_that_does_not_answer_is_an_error(monkeypatch):
    """A process of a pool that merely exits is replaced, and what it was to read is waited for for ever."""
    monkeypatch.setattr(fr.time, "sleep", lambda seconds: None)
    down = SimpleNamespace(get=lambda url, params: SimpleNamespace(status_code=500))
    with pytest.raises(RuntimeError, match="does not answer"):
        fr._ask(down)("https://archive/file.zip")


def test_a_coin_in_dollars_is_made_of_its_pairs_with_dollars_and_with_bitcoin():
    bitcoin = [(h, 10_000.0, 10_100.0, 9_900.0, 10_050.0, 5e6, 2e6) for h in range(5)]
    with_bitcoin = [(h, 0.001, 0.0012, 0.0009, 0.0011, 3.0, 1.0) for h in (0, 1, 2, 7)]
    with_dollars = [(h, 10.4, 12.5, 9.5, 11.2, 1000.0, 600.0) for h in (2, 3)]
    out = fr.in_dollars(with_dollars, with_bitcoin, bitcoin)
    assert [row[0] for row in out] == [0, 1, 2, 3]                    # at 7 nobody knows what a bitcoin cost
    assert out[0] == pytest.approx((0, 10.0, 12.06, 9.0, 11.055, 30_150.0, 10_050.0))
    assert out[2] == pytest.approx((2, 10.0, 12.06, 9.0, 11.055, 31_150.0, 10_650.0))     # the longer pair's price
    assert out[3] == pytest.approx((3, 10.4, 12.5, 9.5, 11.2, 1000.0, 600.0))
    assert fr.in_dollars(with_dollars, [], bitcoin) == with_dollars


def test_the_years_before_the_perps_come_from_the_spot_pairs(tmp_path):
    k = "data/spot/monthly/klines/"
    old = ("AAABTC", "AAAUSDT", "AAAUPUSDT", "BBBBTC", "BTCUSDT", "USDCUSDT")            # UP: a leveraged token
    files = {f"{k}{pair}/1h/{pair}-1h-{m}.zip": _zip("a.csv", _candles(f"{m}-01", n))
             for pair in (*old, "CCCUSDT") for m, n in (("2020-11", 30), ("2020-12", 31), ("2021-01", 31))
             if pair in old or m == "2021-01"}
    bucket = Bucket(files)
    coins = fr.older(tmp_path, bucket)
    assert sorted(coins) == ["AAA", "BBB", "BTC"]
    assert not any("2021-01" in name or "UP" in name or "USDC" in name for name in bucket.asked)
    last, dollars = coins["AAA"].days[-1], sum(100 + 30 * 24 + i for i in range(24))      # of the month's last day
    assert (fr.iso(coins["AAA"].days[0].day), fr.iso(last.day)) == ("2020-11-01", "2020-12-31")
    assert last.usd == pytest.approx(dollars * (1 + 10.5)) and coins["AAA"].funding == {}
    assert coins["BBB"].days[-1].close == pytest.approx(10.5 * 10.5) and coins["BTC"].days[-1].close == 10.5
    asked = len(bucket.asked)
    assert fr.older(tmp_path, bucket)["AAA"].days == coins["AAA"].days and len(bucket.asked) == asked   # kept on disk


def test_the_workflow_replays_the_years_before_the_perps_when_the_request_asks():
    text = (ROOT / ".github" / "workflows" / "perps-research.yml").read_text(encoding="utf-8")
    assert 'echo "older=$(jq -r .replay.older research/perps-request.json)" >> "$GITHUB_OUTPUT"' in text
    assert "${{ steps.req.outputs.older == 'true' && '--older' || '' }}" in text
    assert "path: ~/flow-history/spot" in text                                   # these files never change: kept apart
    request = json.loads((ROOT / "research" / "perps-request.json").read_text(encoding="utf-8"))
    assert isinstance(request["replay"]["older"], bool)
