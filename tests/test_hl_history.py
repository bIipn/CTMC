"""research/hl_history.py: what Hyperliquid's public API still knows about every perp it ever listed, day by day.
Offline: the API is a function that answers from a small made-up exchange."""
from __future__ import annotations

import csv
import gzip
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DAY = 86_400_000
HOUR = 3_600_000
T0 = 1_700_006_400_000                       # 2023-11-15 00:00 UTC


def _script():
    spec = importlib.util.spec_from_file_location("hl_history", ROOT / "research" / "hl_history.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hh = _script()


class Clock:
    def __init__(self):
        self.t = 0.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


class Exchange:
    """Two live coins and a delisted one; DOGE trades the most, then BTC, then OLD."""

    PRICE = {"BTC": 100.0, "DOGE": 10.0, "OLD": 1.0}
    VOLUME = {"BTC": 50.0, "DOGE": 900.0, "OLD": 20.0}

    def __init__(self, days=40):
        self.days = days
        self.asked = []

    def __call__(self, body):
        self.asked.append(body)
        kind = body["type"]
        if kind == "metaAndAssetCtxs":
            return [{"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
                                  {"name": "OLD", "szDecimals": 0, "maxLeverage": 3, "isDelisted": True},
                                  {"name": "DOGE", "szDecimals": 0, "maxLeverage": 10}]},
                    [{"dayNtlVlm": "5000", "openInterest": "7", "markPx": "100", "funding": "0.0000125"},
                     {"dayNtlVlm": "0", "openInterest": "0", "markPx": "1", "funding": "0"},
                     {"dayNtlVlm": "9000", "openInterest": "8", "markPx": "10", "funding": "0.0000125"}]]
        if kind == "candleSnapshot":
            coin = body["req"]["coin"]
            px = self.PRICE[coin]
            assert body["req"]["interval"] == "1d"
            return [{"t": T0 + d * DAY, "T": T0 + (d + 1) * DAY - 1, "s": coin, "i": "1d", "o": str(px), "h": str(px * 2),
                     "l": str(px / 2), "c": str(px), "v": str(self.VOLUME[coin]), "n": 3} for d in range(self.days)]
        if kind == "fundingHistory":
            first = max(body["startTime"], T0)
            first = -(-first // HOUR) * HOUR                 # the next full hour
            hours = range(first, min(body["endTime"], T0 + self.days * DAY - 1) + 1, HOUR)
            return [{"coin": body["coin"], "fundingRate": "0.00001", "premium": "0", "time": t + 13} for t in hours][:500]
        if kind == "l2Book":
            px = self.PRICE[body["coin"]]
            return {"coin": body["coin"], "time": T0, "levels": [
                [{"px": str(px * 0.999), "sz": str(100 / px), "n": 1}, {"px": str(px * 0.99), "sz": str(1000 / px), "n": 1}],
                [{"px": str(px * 1.001), "sz": str(100 / px), "n": 1}, {"px": str(px * 1.01), "sz": str(1000 / px), "n": 1}]]}
        raise AssertionError(body)


def _rows(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_the_budget_waits_until_the_minute_has_room():
    clock = Clock()
    budget = hh.Budget(per_minute=100, clock=clock, sleep=clock.sleep)
    budget.spend(60)
    clock.t = 10.0
    budget.spend(40)                          # exactly full: no wait
    assert clock.slept == []
    budget.spend(30)                          # the first 60 leave the window at 60 s
    assert clock.t == pytest.approx(60.0, abs=0.1)


def test_every_perp_ever_listed_is_kept_with_what_an_order_needs_to_know():
    coins = hh.coins(Exchange()({"type": "metaAndAssetCtxs"}))
    assert [c["coin"] for c in coins] == ["BTC", "OLD", "DOGE"]
    assert [c["delisted"] for c in coins] == [False, True, False]
    assert (coins[2]["max_leverage"], coins[2]["size_decimals"], coins[2]["day_volume"]) == (10, 0, 9000.0)


def test_funding_is_read_page_by_page_and_added_up_per_day():
    api, clock = Exchange(days=40), Clock()          # 960 hours: two pages
    got = hh.funding_days(api, hh.Budget(clock=clock, sleep=clock.sleep), "BTC", T0, T0 + 40 * DAY)
    assert len(got) == 40 and got[0][0] == "2023-11-15"
    assert all(hours == 24 and total == pytest.approx(24e-5) for _, total, hours in got)
    pages = [b for b in api.asked if b["type"] == "fundingHistory"]
    assert len(pages) == 2 and pages[1]["startTime"] > pages[0]["startTime"]


def test_funding_ends_when_a_coin_has_no_more_hours():
    api, clock = Exchange(days=1), Clock()
    assert len(hh.funding_days(api, hh.Budget(clock=clock, sleep=clock.sleep), "OLD", T0, T0 + 400 * DAY)) == 1


def test_the_cost_of_an_order_walks_the_book():
    book = Exchange()({"type": "l2Book", "coin": "BTC"})
    row = hh.order_cost(book, 100.0)
    assert row["mid"] == pytest.approx(100.0) and row["half_spread_bps"] == pytest.approx(10.0)
    assert row["buy_bps"] == pytest.approx(10.0, abs=0.2) and row["sell_bps"] == pytest.approx(10.0, abs=0.2)
    assert hh.order_cost(book, 500.0)["buy_bps"] == pytest.approx(81.9, abs=1.0)     # a fifth at 10 bps, the rest at 100
    assert hh.order_cost(book, 1e9)["buy_bps"] is None                               # the book is not that deep


def test_a_run_saves_candles_funding_and_order_costs_the_most_traded_coin_first(tmp_path):
    api, clock = Exchange(days=40), Clock()
    left = hh.run(api, tmp_path, minutes=60, now=T0 + 40 * DAY, usd=100.0, clock=clock, sleep=clock.sleep)
    assert left == []
    assert [c["coin"] for c in json.loads((tmp_path / "coins.json").read_text())] == ["BTC", "OLD", "DOGE"]
    candles = _rows(tmp_path / "candles.csv.gz")
    assert len(candles) == 120 and candles[0] == {
        "coin": "BTC", "day": "2023-11-15", "open": "100.0", "high": "200.0", "low": "50.0", "close": "100.0",
        "volume": "50.0", "trades": "3"}
    funding = _rows(tmp_path / "funding.csv.gz")
    assert list(dict.fromkeys(r["coin"] for r in funding)) == ["DOGE", "BTC", "OLD"]   # 9,000 5,000 and 20 dollars a day
    assert len(funding) == 120 and funding[0]["day"] == "2023-11-15" and funding[0]["hours"] == "24"
    costs = _rows(tmp_path / "order-costs.csv.gz")
    assert {r["coin"] for r in costs} == {"BTC", "DOGE"}                              # a delisted coin has no book


def test_a_run_that_is_out_of_time_keeps_what_it_has_and_names_the_coins_left(tmp_path):
    api, clock = Exchange(days=40), Clock()

    def slow(body):
        clock.t += 25.0
        return api(body)

    left = hh.run(slow, tmp_path, minutes=4, now=T0 + 40 * DAY, usd=100.0, clock=clock, sleep=clock.sleep)
    assert left and left[-1] == "OLD"
    done = {r["coin"] for r in _rows(tmp_path / "funding.csv.gz")}
    assert done == {"DOGE", "BTC", "OLD"} - set(left)
    assert json.loads((tmp_path / "left.json").read_text()) == left


def test_a_run_carries_on_where_an_earlier_one_was_out_of_time(tmp_path):
    api, clock = Exchange(days=40), Clock()

    def slow(body):
        clock.t += 25.0
        return api(body)

    left = hh.run(slow, tmp_path / "first", minutes=4, now=T0 + 40 * DAY, usd=100.0, clock=clock, sleep=clock.sleep)
    read = {"DOGE", "BTC", "OLD"} - set(left)
    assert read and left
    api = Exchange(days=41)                                       # a day later
    assert hh.run(api, tmp_path / "second", minutes=60, now=T0 + 41 * DAY, usd=100.0, before=tmp_path / "first",
                  clock=clock, sleep=clock.sleep) == []
    assert {b["coin"] for b in api.asked if b["type"] == "fundingHistory"} == set(left)
    funding = _rows(tmp_path / "second" / "funding.csv.gz")
    days = {coin: [r["day"] for r in funding if r["coin"] == coin] for coin in ("DOGE", "BTC", "OLD")}
    assert {coin: len(d) for coin, d in days.items()} == {coin: 40 if coin in read else 41 for coin in days}
    assert [r for r in funding if r["coin"] in read] == _rows(tmp_path / "first" / "funding.csv.gz")
    assert len(_rows(tmp_path / "second" / "candles.csv.gz")) == 3 * 41                       # prices are read anew


def test_the_workflow_runs_it_when_the_request_names_it():
    text = (ROOT / ".github" / "workflows" / "perps-research.yml").read_text(encoding="utf-8")
    assert "contains(fromJSON(needs.plan.outputs.jobs), 'hl-history')" in text
    assert 'research/hl_history.py --out out --minutes "$(jq -r .hl_minutes research/perps-request.json)"' in text
    request = json.loads((ROOT / "research" / "perps-request.json").read_text(encoding="utf-8"))
    assert 0 <= request["hl_minutes"] <= 330             # 0: prices and order costs only, ready in a few minutes
    needs = next(line for line in text.splitlines() if line.strip().startswith("needs: [venues"))
    assert "hl-history" in needs                                                   # its files are published too
    assert '"FETCH_HEAD:runs/$before/hl-history/funding.csv.gz" > before/funding.csv.gz' in text   # the run it continues
    assert "$(test -d before && echo --before before)" in text
