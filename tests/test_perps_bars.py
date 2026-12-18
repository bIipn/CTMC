"""bars.py: timeframe alignment, the plain derivation (resample), BarSeries and the one-venue BarStore.

Everything is fed by hand: no network, no clock. Prices are a seeded random walk with whole-number
volumes, so derived sums are exact and two derivation paths can be compared bar for bar.
"""
from __future__ import annotations

import math
import random
from dataclasses import asdict
from datetime import datetime, timezone

import pytest

from ctmc.perps.bars import BarSeries, BarStore, align, resample, tf_end
from ctmc.perps.models import TF_SECONDS, TIMEFRAMES, Bar, Trade

V = "binance"
MIN, HOUR, DAY, WEEK = 60, 3600, 86400, 604800
T0 = 1736899200                     # 2025-01-15 00:00 UTC, a Wednesday
SPEC_MAXLEN = {"1m": 1500, "5m": 2000, "10m": 1000, "15m": 3000, "30m": 1000, "1h": 1000, "4h": 600,
               "1d": 800, "1w": 300, "1M": 120}
BIG = {tf: 100_000 for tf in TIMEFRAMES}


def utc(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


def bar(t, o=100.0, h=None, l=None, c=None, v=1.0, buy_v=0.5, n=2, src=V, closed=True) -> Bar:
    c = o if c is None else c
    h = max(o, c) + 1.0 if h is None else h
    l = min(o, c) - 1.0 if l is None else l
    return Bar(t, o, h, l, c, v, buy_v, n, closed, src)


def walk(start: int, minutes, seed: int = 7) -> list[Bar]:
    """1m bars at start + 60 * m for each minute offset m (ascending): a seeded random walk.
    Volumes are whole numbers, so every derived sum is exact whatever the order of addition."""
    rng = random.Random(seed)
    px, out = 1000.0, []
    for m in minutes:
        o = px
        c = round(o + rng.uniform(-1, 1), 2)
        h = round(max(o, c) + rng.uniform(0, 0.5), 2)
        l = round(min(o, c) - rng.uniform(0, 0.5), 2)
        v = float(rng.randint(1, 50))
        out.append(Bar(start + 60 * m, o, h, l, c, v, float(rng.randint(0, int(v))), rng.randint(1, 20), True, V))
        px = c
    return out


def trade(ts, px=100.0, sz=1.0, side="long", source=V) -> Trade:
    return Trade(ts, px, sz, side, source)


def feed(store: BarStore, bars, symbol: str = "BTC") -> dict[str, list[Bar]]:
    out: dict[str, list[Bar]] = {}
    for b in bars:
        for tf, closed in store.on_bar_1m(symbol, b).items():
            out.setdefault(tf, []).extend(closed)
    return out


def rows(bars) -> list[dict]:
    return [asdict(b) for b in bars]


# --- align and tf_end ---------------------------------------------------------------------------

def test_align_fixed_timeframes_floor_to_their_length():
    ts = T0 + 5 * HOUR + 37 * MIN + 12.75                     # 05:37:12.75
    assert align(ts, "1m") == T0 + 5 * HOUR + 37 * MIN
    assert align(ts, "5m") == T0 + 5 * HOUR + 35 * MIN
    assert align(ts, "10m") == T0 + 5 * HOUR + 30 * MIN
    assert align(ts, "15m") == T0 + 5 * HOUR + 30 * MIN
    assert align(ts, "30m") == T0 + 5 * HOUR + 30 * MIN
    assert align(ts, "1h") == T0 + 5 * HOUR
    assert align(ts, "4h") == T0 + 4 * HOUR
    assert align(ts, "1d") == T0
    assert align(ts, "1w") == T0 - 2 * DAY                    # Monday 2025-01-13
    assert align(ts, "1M") == utc("2025-01-01T00:00")
    for tf, size in TF_SECONDS.items():
        assert isinstance(align(ts, tf), int)
        assert tf_end(align(ts, tf), tf) == align(ts, tf) + size
        assert tf_end(ts, tf) == align(ts, tf) + size         # an unaligned time ends with its period


def test_week_starts_monday_00_utc():
    monday = utc("2025-01-20T00:00")
    assert datetime.fromtimestamp(monday, timezone.utc).weekday() == 0
    assert align(monday, "1w") == monday
    assert align(monday - 1, "1w") == monday - WEEK           # Sunday 23:59:59 belongs to the week before
    assert align(monday + WEEK - 1, "1w") == monday
    assert tf_end(monday - 1, "1w") == monday
    assert tf_end(monday, "1w") == monday + WEEK


def test_month_end_is_the_first_of_the_next_month_by_calendar():
    dec, jan = utc("2025-12-01T00:00"), utc("2026-01-01T00:00")
    assert tf_end(dec, "1M") == jan
    assert tf_end(jan - 1, "1M") == jan                       # Dec 31 23:59:59
    assert align(jan - 1, "1M") == dec
    assert align(jan, "1M") == jan
    assert tf_end(jan, "1M") == utc("2026-02-01T00:00")
    assert jan - dec == 31 * DAY


@pytest.mark.parametrize("year, days", [(2028, 29), (2026, 28), (2000, 29), (2100, 28)])
def test_february_length_follows_the_leap_year_rule(year, days):
    feb, mar = utc(f"{year}-02-01T00:00"), utc(f"{year}-03-01T00:00")
    assert tf_end(feb, "1M") == mar
    assert mar - feb == days * DAY
    assert align(mar - 1, "1M") == feb
    assert align(feb + 15 * DAY + 123, "1M") == feb
    assert tf_end(mar - 1, "1M") == mar


def test_every_timeframe_brackets_its_time():
    rng = random.Random(3)
    for _ in range(300):
        ts = rng.uniform(1.5e9, 2.0e9)
        for tf in TIMEFRAMES:
            start, end = align(ts, tf), tf_end(ts, tf)
            assert start <= ts < end
            assert align(start, tf) == start and align(end, tf) == end
            assert tf_end(start, tf) == end
            if tf in TF_SECONDS:
                assert end - start == TF_SECONDS[tf]
            else:
                assert 28 * DAY <= end - start <= 31 * DAY
                assert datetime.fromtimestamp(start, timezone.utc).day == 1
        assert datetime.fromtimestamp(align(ts, "1w"), timezone.utc).weekday() == 0


@pytest.mark.parametrize("bad", ["2m", "1y", "", "1W"])
def test_unknown_timeframe_is_an_error(bad):
    with pytest.raises(ValueError):
        align(T0, bad)
    with pytest.raises(ValueError):
        tf_end(T0, bad)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, None, "1736899200", True])
def test_a_time_that_is_not_a_finite_number_is_an_error(bad):
    with pytest.raises(ValueError):
        align(bad, "1m")
    with pytest.raises(ValueError):
        tf_end(bad, "1M")


# --- resample -----------------------------------------------------------------------------------

def test_resample_aggregates_children_with_the_live_rules():
    kids = [bar(T0 + i * MIN, o=100.0 + i, c=100.5 + i, v=1.0 + i) for i in range(10)]
    out = resample(kids, "5m")
    assert [b.t for b in out] == [T0, T0 + 5 * MIN]
    first = out[0]
    assert (first.o, first.c) == (100.0, 104.5)
    assert first.h == max(k.h for k in kids[:5]) and first.l == min(k.l for k in kids[:5])
    assert first.v == 15.0 and first.buy_v == 2.5 and first.n == 10
    assert first.closed is True and first.src == V


def test_resample_unknown_flow_or_count_in_a_child_makes_the_parent_unknown():
    kids = [bar(T0 + i * MIN) for i in range(10)]
    kids[2] = bar(T0 + 2 * MIN, buy_v=None)
    kids[7] = bar(T0 + 7 * MIN, n=None)
    first, second = resample(kids, "5m")
    assert first.buy_v is None and first.n == 10
    assert second.buy_v == 2.5 and second.n is None


def test_resample_drops_a_partial_first_period_and_the_incomplete_last_one():
    kids = [bar(T0 + i * MIN) for i in range(2, 14)]          # 00:02 .. 00:13
    assert [b.t for b in resample(kids, "5m")] == [T0 + 5 * MIN]
    assert resample(kids[:3], "5m") == []                     # 00:02-00:04 only: a partial first period
    assert [b.t for b in resample([bar(T0 + i * MIN) for i in range(5)], "5m")] == [T0]
    assert resample([bar(T0)], "5m") == []                     # one child proves nothing complete


def test_resample_closes_a_period_with_missing_minutes_once_a_later_child_exists():
    kids = [bar(T0 + i * MIN) for i in (0, 1, 2, 6, 7, 8, 9)]
    a, b = resample(kids, "5m")
    assert (a.t, a.v) == (T0, 3.0)                            # 00:03 and 00:04 missing: closed by 00:06
    assert (b.t, b.v) == (T0 + 5 * MIN, 4.0)                  # 00:05 missing: completed by 00:09


def test_resample_10m_from_5m_closes_the_period_its_last_child_completes():
    kids = [bar(T0 + i * 300, v=2.0) for i in range(6)]       # 5m bars 00:00 .. 00:25
    assert [(b.t, b.v) for b in resample(kids, "10m")] == [(T0, 4.0), (T0 + 600, 4.0), (T0 + 1200, 4.0)]


def test_resample_until_closes_the_periods_that_ended_by_then():
    kids = [bar(T0 + i * 300, v=2.0) for i in range(5)]       # 5m bars 00:00 .. 00:20; 00:25 is missing
    plain = resample(kids, "10m")
    assert [(b.t, b.v) for b in plain] == [(T0, 4.0), (T0 + 600, 4.0)]      # nothing proves 00:20-00:30 over
    seam = T0 + 1800
    out = resample(kids, "10m", until=seam)
    assert [(b.t, b.v, b.closed) for b in out] == [(T0, 4.0, True), (T0 + 600, 4.0, True), (T0 + 1200, 2.0, True)]
    assert rows(out[:2]) == rows(plain)
    assert rows(resample(kids, "10m", until=seam - 1)) == rows(plain)       # the last period is not over yet
    assert rows(resample(kids, "10m", until=seam + 0.5)) == rows(out)       # whole seconds, floored
    assert rows(resample(kids, "10m", until=None)) == rows(plain)
    assert rows(resample(kids[1:], "10m", until=seam)) == rows(out[1:])     # a partial first period stays out
    for bad in (math.nan, math.inf, "1800", True):
        with pytest.raises(ValueError):
            resample(kids, "10m", until=bad)


def test_resample_until_lets_the_10m_seed_close_the_last_period_before_the_seam():
    # the engine builds the 10m seed from the seeded 5m bars; the venue has not published the 23:55 5m
    # bar yet, but the 23:50 10m period ends at the seam, so it is closed and the seed keeps it
    day = utc("2025-02-18T00:00")
    seam = day + DAY
    fives = [bar(day + i * 300, o=100.0 + i % 7, v=1.0) for i in range(287)]   # 00:00 .. 23:50
    assert fives[-1].t == seam - 600
    plain, sealed = resample(fives, "10m"), resample(fives, "10m", until=seam)
    assert len(plain) == 143 and len(sealed) == 144
    assert rows(sealed[:-1]) == rows(plain) and (sealed[-1].t, sealed[-1].v) == (seam - 600, 1.0)
    store = BarStore(["BTC"], venue=V, maxlen=BIG)
    assert store.seed("BTC", "10m", sealed, seam) == 144
    assert store.closed("BTC", "10m")[-1].t == seam - 600


def test_resample_days_into_weeks_and_calendar_months():
    start = utc("2025-01-01T00:00")                           # a Wednesday, the first of January
    days = [bar(start + i * DAY, o=100.0 + i, c=100.0 + i) for i in range(59)]   # Jan 1 .. Feb 28
    weeks = resample(days, "1w")
    assert [w.t for w in weeks] == [utc("2025-01-06T00:00") + k * WEEK for k in range(7)]
    assert all(w.v == 7.0 for w in weeks)
    months = resample(days, "1M")
    assert [(m.t, m.v) for m in months] == [(start, 31.0), (utc("2025-02-01T00:00"), 28.0)]
    assert (months[0].o, months[0].c, months[1].c) == (100.0, 130.0, 158.0)


def test_resample_keeps_a_common_source_and_never_builds_a_shorter_timeframe():
    mixed = [bar(T0 + i * MIN, src="okx" if i == 3 else V) for i in range(10)]
    first, second = resample(mixed, "5m")
    assert (first.src, second.src) == ("", V)                 # one child from elsewhere: source unknown
    hours = [bar(T0 + i * HOUR) for i in range(5)]
    assert resample(hours, "5m") == [] and resample(hours, "1h") != []


def test_resample_skips_forming_duplicate_and_out_of_order_children():
    kids = [bar(T0 + i * MIN) for i in range(5)]
    noisy = [kids[0], kids[1], kids[1], bar(T0, o=500.0), kids[2], kids[3],
             bar(T0 + 4 * MIN, closed=False), kids[4]]
    assert rows(resample(noisy, "5m")) == rows(resample(kids, "5m"))
    with pytest.raises(ValueError):
        resample(kids, "2m")


# --- BarSeries ----------------------------------------------------------------------------------

def test_bar_series_is_bounded_and_strictly_increasing():
    s = BarSeries("5m", 3)
    assert s.current is None and list(s.closed) == []
    for i in range(5):
        assert s.add(bar(T0 + i * 300)) is True
    assert [b.t for b in s.closed] == [T0 + 600, T0 + 900, T0 + 1200]
    assert s.add(bar(T0 + 1200)) is False                     # not newer
    assert s.add(bar(T0)) is False
    assert s.rejected == 2
    assert [b.t for b in s.last(2)] == [T0 + 900, T0 + 1200]
    assert s.last(0) == [] and len(s.last(10)) == 3


# --- BarStore: construction ---------------------------------------------------------------------

def test_store_uses_the_spec_default_maxlen_and_accepts_overrides():
    store = BarStore(["BTC", "ETH"], venue=V)
    assert store.venue == V
    for tf, n in SPEC_MAXLEN.items():
        assert store.series("BTC", tf).closed.maxlen == n
    custom = BarStore(["BTC"], maxlen={"1m": 10})
    assert custom.series("BTC", "1m").closed.maxlen == 10
    assert custom.series("BTC", "5m").closed.maxlen == 2000
    for bad in ({"2m": 5}, {"1m": 0}, {"1m": 2.5}):
        with pytest.raises(ValueError):
            BarStore(["BTC"], maxlen=bad)
    with pytest.raises(KeyError):
        store.series("DOGE", "1m")
    with pytest.raises(KeyError):
        store.on_trade("DOGE", trade(T0))


def test_symbols_are_kept_apart():
    store = BarStore(["BTC", "ETH"], venue=V)
    store.on_bar_1m("ETH", bar(T0, c=3000.0))
    assert store.closed("BTC", "1m") == [] and store.last_price("BTC") is None
    assert store.last_price("ETH") == 3000.0 and store.last_1m("ETH") == T0


def test_closed_returns_the_last_n_oldest_first():
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0 + i * MIN) for i in range(5)])
    assert [b.t for b in store.closed("BTC", "1m", 2)] == [T0 + 3 * MIN, T0 + 4 * MIN]
    assert len(store.closed("BTC", "1m")) == 5 and store.closed("BTC", "1m", 0) == []


def test_closed_until_takes_the_tail_of_the_bars_closed_by_then():
    # the close-time filter comes first and the tail after it, so bars stored after `until` (a replay,
    # or a decision computed late) never shorten the window
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0 + i * MIN) for i in range(30)])
    cut = T0 + 20 * MIN                                       # minutes 0-19 had closed by then
    assert [b.t for b in store.closed("BTC", "1m", 5, until=cut)] == [T0 + k * MIN for k in range(15, 20)]
    assert store.closed("BTC", "1m", 5, until=cut + 59.5) == store.closed("BTC", "1m", 5, until=cut)
    assert [b.t for b in store.closed("BTC", "1m", until=cut)] == [T0 + k * MIN for k in range(20)]
    assert store.closed("BTC", "1m", 50, until=cut) == store.closed("BTC", "1m", until=cut)
    assert store.closed("BTC", "1m", 0, until=cut) == [] and store.closed("BTC", "1m", 3, until=T0) == []
    assert store.closed("BTC", "1m", 3, until=T0 + 10 * DAY) == store.closed("BTC", "1m", 3)
    # a derived bar counts from its end: [00:15, 00:20) had closed at 00:24, [00:20, 00:25) had not
    assert [b.t for b in store.closed("BTC", "5m", 2, until=cut + 4 * MIN)] == [T0 + 10 * MIN, T0 + 15 * MIN]
    # a month ends on the 1st of the next month by the calendar
    months = BarStore(["BTC"], venue=V)
    jan1, mar1, apr1 = utc("2025-01-01"), utc("2025-03-01"), utc("2025-04-01")
    months.seed("BTC", "1d", [bar(jan1 + k * DAY) for k in range(90)], until=apr1)
    assert [b.t for b in months.closed("BTC", "1M")] == [jan1, utc("2025-02-01"), mar1]
    assert [b.t for b in months.closed("BTC", "1M", until=mar1)] == [jan1, utc("2025-02-01")]
    assert [b.t for b in months.closed("BTC", "1M", 5, until=mar1 - 1)] == [jan1]
    for bad in (math.nan, math.inf, "soon", True):
        with pytest.raises(ValueError):
            store.closed("BTC", "1m", 5, until=bad)
    with pytest.raises(TypeError):
        store.closed("BTC", "1m", 5, cut)                     # until is keyword-only


# --- BarStore: trades and the forming bar -------------------------------------------------------

def test_trades_build_the_forming_1m_bar():
    store = BarStore(["BTC"], venue=V)
    assert store.last_price("BTC") is None and store.last_1m("BTC") is None
    m = T0 + 10 * MIN
    for ts, px, sz, side in [(m + 1, 100.0, 1.0, "long"), (m + 20, 103.0, 2.0, "short"),
                             (m + 30, 98.0, 0.5, "long"), (m + 59.9, 101.0, 1.5, "short")]:
        assert store.on_trade("BTC", trade(ts, px, sz, side)) == {}
    f = store.series("BTC", "1m").current
    assert (f.t, f.o, f.h, f.l, f.c) == (m, 100.0, 103.0, 98.0, 101.0)
    assert (f.v, f.buy_v, f.n, f.closed, f.src) == (5.0, 1.5, 4, False, V)
    assert store.last_price("BTC") == 101.0
    assert store.last_1m("BTC") is None and store.closed("BTC", "1m") == []


def test_open_and_close_follow_trade_time_inside_the_minute():
    store = BarStore(["BTC"], venue=V)
    store.on_trade("BTC", trade(T0 + 30, 100.0))
    store.on_trade("BTC", trade(T0 + 10, 95.0))               # arrived late but traded first: the open
    store.on_trade("BTC", trade(T0 + 20, 97.0))               # traded before the 30 s trade: not the close
    f = store.series("BTC", "1m").current
    assert (f.o, f.c, f.l, f.h, f.n) == (95.0, 100.0, 95.0, 100.0, 3)


def test_buy_volume_is_a_known_zero_without_taker_buys_and_unknown_for_an_unknown_side():
    store = BarStore(["BTC"], venue=V)
    store.on_trade("BTC", trade(T0 + 5, side="short"))
    store.on_trade("BTC", trade(T0 + 6, 99.0, 2.0, side="short"))
    assert store.series("BTC", "1m").current.buy_v == 0.0
    store.on_trade("BTC", trade(T0 + 7, side="?"))            # we cannot say whether the taker bought
    assert store.series("BTC", "1m").current.buy_v is None


def test_a_trade_in_a_later_minute_closes_the_forming_bar():
    store = BarStore(["BTC"], venue=V)
    store.on_trade("BTC", trade(T0 + 10, 100.0))
    out = store.on_trade("BTC", trade(T0 + 65, 101.0))
    assert list(out) == ["1m"]
    (b,) = out["1m"]
    assert (b.t, b.c, b.closed) == (T0, 100.0, True)
    assert store.last_1m("BTC") == T0 and store.series("BTC", "1m").current.t == T0 + MIN
    assert store.last_price("BTC") == 101.0
    assert store.gaps("BTC", 0) == []


def test_late_trades_are_ignored_and_counted():
    store = BarStore(["BTC"], venue=V)
    store.on_trade("BTC", trade(T0 + 70, 100.0))              # forming 00:01
    assert store.on_trade("BTC", trade(T0 + 59, 90.0)) == {}  # older than the forming bar's open
    assert store.late_trades == 1 and store.series("BTC", "1m").current.l == 100.0
    store.flush("BTC", T0 + 125)                              # closes 00:01
    assert store.on_trade("BTC", trade(T0 + 119, 90.0)) == {}  # inside the closed minute
    assert store.late_trades == 2 and store.closed("BTC", "1m")[-1].l == 100.0


def test_other_venues_are_rejected_and_counted():
    store = BarStore(["BTC"], venue=V)
    assert store.on_trade("BTC", trade(T0 + 1, source="okx")) == {}
    assert store.on_bar_1m("BTC", bar(T0, src="hyperliquid")) == {}
    assert store.foreign == 2
    assert store.series("BTC", "1m").current is None and store.closed("BTC", "1m") == []
    store.on_trade("BTC", trade(T0 + 2, source=""))           # unknown source: accepted
    assert store.series("BTC", "1m").current.src == V
    out = store.on_bar_1m("BTC", bar(T0 + MIN, src=""))
    assert [b.src for b in out["1m"]] == [V, V]
    anywhere = BarStore(["BTC"])                              # no venue set: nothing is foreign
    anywhere.on_bar_1m("BTC", bar(T0, src="okx"))
    assert anywhere.foreign == 0 and anywhere.closed("BTC", "1m")[0].src == "okx"


@pytest.mark.parametrize("ts, px, sz", [(T0 + 1, math.nan, 1.0), (T0 + 1, 100.0, 0.0), (T0 + 1, -5.0, 1.0),
                                        (T0 + 1, 100.0, math.inf), (T0 + 1, 100.0, -1.0), (math.nan, 100.0, 1.0)])
def test_malformed_trades_are_dropped(ts, px, sz):
    store = BarStore(["BTC"], venue=V)
    assert store.on_trade("BTC", trade(ts, px, sz)) == {}
    assert store.invalid == 1 and store.series("BTC", "1m").current is None


def test_a_trade_stamped_far_after_its_arrival_is_dropped():
    # one corrupt time an hour ahead would otherwise make every real trade after it late
    store = BarStore(["BTC"], venue=V)
    assert store.on_trade("BTC", trade(T0 + HOUR), recv_ts=T0 + 5) == {}
    assert store.invalid == 1 and store.series("BTC", "1m").current is None
    store.on_trade("BTC", trade(T0 + 7), recv_ts=T0 + 8)
    assert store.series("BTC", "1m").current.t == T0 and store.late_trades == 0


def test_malformed_bars_are_dropped_and_impossible_parts_become_unknown():
    store = BarStore(["BTC"], venue=V)
    for b in (bar(T0, h=99.0, l=101.0), bar(T0, o=math.nan), bar(T0, v=-1.0), bar(T0 + 30), bar(T0, closed=False)):
        assert store.on_bar_1m("BTC", b) == {}
    assert store.invalid == 5 and store.closed("BTC", "1m") == []
    store.on_bar_1m("BTC", bar(T0, v=1.0, buy_v=5.0, n=-3))   # more taker buys than volume, negative count
    b = store.closed("BTC", "1m")[0]
    assert b.buy_v is None and b.n is None and b.v == 1.0


FAR = 300_000_000_000               # about the year 11476: past any calendar date
HUGE = 10 ** 400                    # a whole number from JSON that no float can hold


@pytest.mark.parametrize("day", [FAR // DAY * DAY, -FAR // DAY * DAY],
                         ids=["year 11476", "before year 1"])
def test_input_at_an_impossible_time_is_dropped_and_never_raises(day):
    # a whole day at such a time used to crash the month builder from inside the feed loop
    bars = BarStore(["BTC"], venue=V)
    for t in (day, day + DAY - MIN, day + DAY):
        assert bars.on_bar_1m("BTC", bar(t)) == {}
    trades = BarStore(["BTC"], venue=V)
    for ts in (day + 1, day + DAY - 30, day + DAY + 5):
        assert trades.on_trade("BTC", trade(ts)) == {}
    seeded = BarStore(["BTC"], venue=V)
    assert seeded.seed("BTC", "1d", [bar(day)], until=day + DAY) == 0
    assert (bars.invalid, trades.invalid, seeded.invalid) == (3, 3, 1)
    for store in (bars, trades, seeded):
        assert store.last_1m("BTC") is None and store.series("BTC", "1m").current is None
        assert all(store.closed("BTC", tf) == [] for tf in TIMEFRAMES)
    bars.on_bar_1m("BTC", bar(T0))                            # real minutes after it still count
    assert bars.last_1m("BTC") == T0


def test_times_from_the_epoch_to_the_last_month_a_calendar_can_end_are_taken():
    last_day = utc("9999-11-30T00:00")
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(last_day + m * MIN) for m in range(1440)])
    assert [b.t for b in store.closed("BTC", "1d")] == [last_day] and store.invalid == 0
    assert store.on_bar_1m("BTC", bar(last_day + DAY)) == {} and store.invalid == 1   # 9999-12-01
    epoch = BarStore(["BTC"], venue=V)
    epoch.on_trade("BTC", trade(0.5))
    assert epoch.series("BTC", "1m").current.t == 0 and epoch.invalid == 0
    assert epoch.on_bar_1m("BTC", bar(0))["1m"][0].t == 0
    before = BarStore(["BTC"], venue=V)
    assert before.on_trade("BTC", trade(-0.5)) == {} and before.on_bar_1m("BTC", bar(-MIN)) == {}
    assert before.invalid == 2


def test_a_number_too_big_for_a_float_is_bad_data_not_a_crash():
    # JSON reads a long run of digits as an int that float() cannot hold
    store = BarStore(["BTC"], venue=V)
    for t in (trade(HUGE), trade(T0 + 1, px=HUGE), trade(T0 + 1, sz=HUGE)):
        assert store.on_trade("BTC", t) == {}
    for b in (bar(HUGE * MIN), Bar(T0, HUGE, HUGE, HUGE, HUGE, 1.0, None, None, True, V), bar(T0, v=HUGE)):
        assert store.on_bar_1m("BTC", b) == {}
    assert store.invalid == 6 and store.series("BTC", "1m").current is None
    store.on_trade("BTC", trade(T0 + 1), recv_ts=HUGE)       # an unusable receive time is no receive time
    assert store.series("BTC", "1m").current.t == T0 and store.skew("BTC") is None
    assert store.flush("BTC", HUGE) == {} and store.series("BTC", "1m").current is not None
    store.clear_gap("BTC", T0, HUGE)
    out = store.on_bar_1m("BTC", bar(T0 + MIN, buy_v=HUGE, n=HUGE))
    assert [b.t for b in out["1m"]] == [T0, T0 + MIN]
    assert out["1m"][-1].buy_v is None and out["1m"][-1].n is None       # impossible parts: unknown
    assert store.invalid == 6 and store.gaps("BTC", 0) == []
    with pytest.raises(ValueError):
        align(HUGE, "1m")
    with pytest.raises(ValueError):
        store.seed("BTC", "1m", [], until=HUGE)


# --- BarStore: venue 1m bars --------------------------------------------------------------------

def test_the_venue_bar_replaces_our_forming_bar():
    store = BarStore(["BTC"], venue=V)
    store.on_trade("BTC", trade(T0 + 5, 100.0))
    store.on_trade("BTC", trade(T0 + 40, 102.0, side="short"))
    venue = Bar(T0, 99.5, 102.5, 99.0, 101.0, 7.0, 4.0, 9, True, V)
    out = store.on_bar_1m("BTC", venue)
    assert rows(out["1m"]) == rows([venue])
    assert store.series("BTC", "1m").current is None
    assert store.last_1m("BTC") == T0 and store.last_price("BTC") == 101.0


def test_a_later_venue_bar_closes_the_forming_bar_first():
    store = BarStore(["BTC"], venue=V)
    store.on_trade("BTC", trade(T0 + 5, 100.0))
    out = store.on_bar_1m("BTC", bar(T0 + MIN, o=100.0, c=100.2))
    assert [(b.t, b.c) for b in out["1m"]] == [(T0, 100.0), (T0 + MIN, 100.2)]
    assert store.series("BTC", "1m").current is None


def test_bars_at_or_before_the_last_closed_minute_are_late():
    store = BarStore(["BTC"], venue=V)
    store.on_bar_1m("BTC", bar(T0 + MIN))
    assert store.on_bar_1m("BTC", bar(T0 + MIN, o=200.0)) == {}
    assert store.on_bar_1m("BTC", bar(T0)) == {}
    assert store.late_bars == 2
    store.on_trade("BTC", trade(T0 + 3 * MIN + 1))            # forming 00:03
    assert store.on_bar_1m("BTC", bar(T0 + 2 * MIN)) == {}    # older than the forming bar: 1m stays increasing
    assert store.late_bars == 3
    assert [(b.t, b.o) for b in store.closed("BTC", "1m")] == [(T0 + MIN, 100.0)]


# --- BarStore: derivation -----------------------------------------------------------------------

def test_a_derived_bar_closes_with_the_child_that_completes_it():
    store = BarStore(["BTC"], venue=V)
    kids = [bar(T0 + i * MIN, o=100.0 + i, c=100.0 + i) for i in range(5)]
    for k in kids[:4]:
        assert list(store.on_bar_1m("BTC", k)) == ["1m"]
    forming = store.series("BTC", "5m").current
    assert (forming.t, forming.closed, forming.v) == (T0, False, 4.0)
    out = store.on_bar_1m("BTC", kids[4])
    assert list(out) == ["1m", "5m"]
    assert rows(out["5m"]) == rows(resample(kids, "5m"))
    assert store.series("BTC", "5m").current is None


def test_a_child_of_a_later_period_closes_the_open_derived_bar():
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0 + i * MIN) for i in range(4)])
    out = store.on_bar_1m("BTC", bar(T0 + 6 * MIN))
    assert [(b.t, b.v) for b in out["5m"]] == [(T0, 4.0)]
    assert store.gaps("BTC", 0) == [(T0 + 4 * MIN, T0 + 6 * MIN)]


def test_a_trade_that_opens_a_later_period_closes_the_open_derived_bar():
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0 + i * MIN) for i in range(4)])
    out = store.on_trade("BTC", trade(T0 + 5 * MIN + 7))
    assert list(out) == ["5m"]                                # no child of 00:00-00:05 can arrive any more
    assert [(b.t, b.v) for b in out["5m"]] == [(T0, 4.0)]
    assert store.gaps("BTC", 0) == [(T0 + 4 * MIN, T0 + 5 * MIN)]


def test_one_call_returns_every_timeframe_it_closed_in_time_order():
    store = BarStore(["BTC"], venue=V)
    day = walk(T0, range(1440))
    feed(store, day[:-1])
    out = store.on_bar_1m("BTC", day[-1])
    assert list(out) == ["1m", "5m", "10m", "15m", "30m", "1h", "4h", "1d"]   # a Wednesday: 1w and 1M not started
    assert all(len(bars) == 1 for bars in out.values())
    assert out["1d"][0].t == T0 and out["4h"][0].t == T0 + 20 * HOUR
    store.on_trade("BTC", trade(T0 + DAY + 1))
    out = store.on_bar_1m("BTC", bar(T0 + DAY + MIN))
    assert [b.t for b in out["1m"]] == [T0 + DAY, T0 + DAY + MIN]


def test_a_partial_first_4h_and_1d_never_enter_history():
    store = BarStore(["BTC"], venue=V, maxlen=BIG)
    feed(store, walk(T0 + HOUR, range(47 * 60)))              # 01:00 day 0 .. 23:59 day 1
    assert [b.t for b in store.closed("BTC", "4h")] == [T0 + k * 4 * HOUR for k in range(1, 12)]
    assert [b.t for b in store.closed("BTC", "1d")] == [T0 + DAY]
    assert store.closed("BTC", "1h")[0].t == T0 + HOUR       # 01:00 is the first child of its hour: kept
    assert store.series("BTC", "4h").current is None


# --- BarStore: flush and skew -------------------------------------------------------------------

def test_flush_waits_for_the_grace_period():
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0 + i * MIN) for i in range(4)])
    assert store.flush("BTC", T0 + 9 * MIN) == {}             # nothing forming
    store.on_trade("BTC", trade(T0 + 4 * MIN + 3))
    assert store.flush("BTC", T0 + 5 * MIN + 1.9) == {}
    assert store.flush("BTC", math.nan) == {}
    out = store.flush("BTC", T0 + 5 * MIN + 2.0)
    assert list(out) == ["1m", "5m"] and out["1m"][0].t == T0 + 4 * MIN
    assert store.series("BTC", "1m").current is None
    store.on_trade("BTC", trade(T0 + 5 * MIN + 30))
    assert store.flush("BTC", T0 + 6 * MIN + 0.5, grace_s=0.5)["1m"][0].t == T0 + 5 * MIN


def test_flush_with_a_vm_clock_ahead_of_the_venue():
    store = BarStore(["BTC"], venue=V)
    m = T0 + 10 * MIN
    for k in range(5):
        store.on_trade("BTC", trade(m + 10 + k), recv_ts=m + 10 + k + 3.0)
    assert store.skew("BTC") == 3.0
    assert store.flush("BTC", m + 64.9) == {}                 # our clock 64.9 s, the venue's 61.9 s
    assert store.flush("BTC", m + 65.0)["1m"][0].t == m


def test_flush_with_a_vm_clock_behind_the_venue():
    store = BarStore(["BTC"], venue=V)
    m = T0 + 10 * MIN
    store.on_trade("BTC", trade(m + 50), recv_ts=m + 47.0)
    assert store.skew("BTC") == -3.0
    assert store.flush("BTC", m + 58.9) == {}
    assert store.flush("BTC", m + 59.0)["1m"][0].t == m      # the venue's minute ended 2 s ago


def test_skew_is_the_median_of_the_last_minute_of_trades():
    store = BarStore(["BTC"], venue=V)
    assert store.skew("BTC") is None
    store.on_trade("BTC", trade(T0 + 1))                      # no receive time: no sample
    assert store.skew("BTC") is None
    store.on_trade("BTC", trade(T0 + 2), recv_ts=T0 + 12.0)   # 10 s
    store.on_trade("BTC", trade(T0 + 30), recv_ts=T0 + 32.0)  # 2 s
    store.on_trade("BTC", trade(T0 + 40), recv_ts=T0 + 44.0)  # 4 s
    assert store.skew("BTC") == 4.0
    store.on_trade("BTC", trade(T0 + 72), recv_ts=T0 + 73.0)  # 1 s; the 10 s sample is now over a minute old
    assert store.skew("BTC") == 2.0
    store.on_trade("BTC", trade(T0 + 75, source="okx"), recv_ts=T0 + 500.0)   # another venue's clock
    assert store.skew("BTC") == 2.0


# --- BarStore: gaps -----------------------------------------------------------------------------

def test_missing_minutes_are_recorded_as_a_gap_and_never_filled():
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0), bar(T0 + MIN), bar(T0 + 4 * MIN)])
    assert store.gaps("BTC", 0) == [(T0 + 2 * MIN, T0 + 4 * MIN)]
    assert store.gaps("BTC", T0 + 3 * MIN + 59) == [(T0 + 2 * MIN, T0 + 4 * MIN)]
    assert store.gaps("BTC", T0 + 4 * MIN) == []
    assert [b.t for b in store.closed("BTC", "1m")] == [T0, T0 + MIN, T0 + 4 * MIN]


def test_a_trade_after_whole_silent_minutes_records_a_gap():
    store = BarStore(["BTC"], venue=V)
    store.on_bar_1m("BTC", bar(T0))
    store.on_trade("BTC", trade(T0 + 3 * MIN + 5))
    assert store.gaps("BTC", 0) == [(T0 + MIN, T0 + 3 * MIN)]
    store.on_trade("BTC", trade(T0 + 4 * MIN + 1))            # the next minute: no new gap
    assert store.gaps("BTC", 0) == [(T0 + MIN, T0 + 3 * MIN)]


def test_clear_gap_removes_minutes_without_inventing_bars():
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0), bar(T0 + 6 * MIN)])
    store.clear_gap("BTC", T0 + 2 * MIN, T0 + 4 * MIN)
    assert store.gaps("BTC", 0) == [(T0 + MIN, T0 + 2 * MIN), (T0 + 4 * MIN, T0 + 6 * MIN)]
    store.clear_gap("BTC", T0, T0 + 10 * MIN)
    assert store.gaps("BTC", 0) == []
    assert [b.t for b in store.closed("BTC", "1m")] == [T0, T0 + 6 * MIN]
    assert store.clear_gap("BTC", T0 + 100, T0 + 50) == {}    # an empty range changes and closes nothing
    assert store.clear_gap("BTC", math.nan, T0 + 50) == {}


def test_minutes_cleared_before_the_next_trade_never_become_a_gap():
    # the hub reports venue-empty minutes before it releases the buffered trade (6.14)
    store = BarStore(["BTC"], venue=V)
    store.on_bar_1m("BTC", bar(T0))
    store.clear_gap("BTC", T0 + MIN, T0 + 3 * MIN)
    store.on_trade("BTC", trade(T0 + 3 * MIN + 10))
    assert store.gaps("BTC", 0) == []
    store.on_bar_1m("BTC", bar(T0 + 5 * MIN))                 # 00:04 was not cleared: a real gap
    assert store.gaps("BTC", 0) == [(T0 + 4 * MIN, T0 + 5 * MIN)]


def test_clear_gap_closes_the_period_whose_last_minute_it_confirms_empty():
    # the period's missing minutes are known to be empty, so it is complete now, not when a later
    # minute begins: a decision bar whose last minute had no trades closes at its boundary
    store = BarStore(["BTC"], venue=V)
    kids = [bar(T0 + i * MIN, o=100.0 + i, c=100.5 + i, v=1.0 + i) for i in range(4)]   # 00:00 .. 00:03
    feed(store, kids)
    out = store.clear_gap("BTC", T0 + 4 * MIN, T0 + 5 * MIN)                          # 00:04 had no trades
    assert list(out) == ["5m"]
    assert rows(out["5m"]) == rows(resample(kids, "5m", until=T0 + 5 * MIN))
    assert (out["5m"][0].t, out["5m"][0].v, out["5m"][0].c) == (T0, 10.0, 103.5)
    assert rows(store.closed("BTC", "5m")) == rows(out["5m"]) and store.series("BTC", "5m").current is None
    later = store.on_bar_1m("BTC", bar(T0 + 5 * MIN))
    assert list(later) == ["1m"] and store.gaps("BTC", 0) == []                         # nothing closes twice
    assert [b.t for b in store.closed("BTC", "1m")] == [k.t for k in kids] + [T0 + 5 * MIN]   # no bar invented


def test_clear_gap_closes_every_timeframe_that_ends_with_the_cleared_range():
    store = BarStore(["BTC"], venue=V, maxlen=BIG)
    hour = walk(T0, range(55))                                                        # 00:00 .. 00:54
    feed(store, hour)
    out = store.clear_gap("BTC", T0 + 55 * MIN, T0 + HOUR)                            # 00:55 .. 00:59 empty
    assert list(out) == ["10m", "15m", "30m", "1h"]           # 5m closed with 00:54; 4h and 1d run on
    for tf, closed in out.items():
        assert rows(closed) == rows(resample(hour, tf, until=T0 + HOUR)[-1:]), tf
        assert store.series("BTC", tf).current is None
    assert store.series("BTC", "4h").current is not None and store.series("BTC", "1d").current is not None
    assert store.on_bar_1m("BTC", bar(T0 + HOUR)).keys() == {"1m"}


def test_clear_gap_keeps_a_period_open_while_one_of_its_minutes_is_unaccounted_for():
    # a period whose last minute is missing and not cleared still closes when a later minute begins
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0 + i * MIN) for i in range(3)])                               # 00:00 .. 00:02
    assert store.clear_gap("BTC", T0 + 3 * MIN, T0 + 4 * MIN) == {}                  # 00:04 still unknown
    assert store.series("BTC", "5m").current is not None
    out = store.clear_gap("BTC", T0 + 4 * MIN, T0 + 5 * MIN)                          # now every minute is known
    assert [(b.t, b.v) for b in out["5m"]] == [(T0, 3.0)]
    # 00:03 is neither a bar nor confirmed empty: closing at 00:04's confirmation would hide that minute,
    # whose gap is only recorded when a later minute begins, so the period waits for that minute
    held = BarStore(["BTC"], venue=V)
    feed(held, [bar(T0 + i * MIN) for i in range(3)])
    assert held.clear_gap("BTC", T0 + 4 * MIN, T0 + 5 * MIN) == {}
    out = held.on_bar_1m("BTC", bar(T0 + 5 * MIN))
    assert [(b.t, b.v) for b in out["5m"]] == [(T0, 3.0)]
    assert held.gaps("BTC", 0) == [(T0 + 3 * MIN, T0 + 4 * MIN)]


def test_clear_gap_never_closes_the_period_of_the_minute_still_forming():
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0 + i * MIN) for i in range(4)])
    store.on_trade("BTC", trade(T0 + 4 * MIN + 5))                                   # 00:04 is forming
    assert store.clear_gap("BTC", T0 + 4 * MIN, T0 + 5 * MIN) == {}                  # the trade wins
    assert store.series("BTC", "5m").current is not None
    out = store.flush("BTC", T0 + 5 * MIN + 2.0)
    assert [(b.t, b.v) for b in out["5m"]] == [(T0, 5.0)]


def test_clear_gap_that_ends_a_day_closes_the_day_and_the_week_it_completes():
    U = utc("2025-03-26T00:00")                               # a Wednesday; March 2025 ends on a Monday
    first = utc("2025-03-01T00:00")
    store = BarStore(["BTC"], venue=V)
    store.seed("BTC", "1d", [bar(first + i * DAY) for i in range((U - first) // DAY)], U)
    for day in range(4):                                      # Wednesday .. Saturday, two minutes a day
        store.on_bar_1m("BTC", bar(U + day * DAY))
        store.on_bar_1m("BTC", bar(U + (day + 1) * DAY - MIN))
    sunday = U + 4 * DAY
    store.on_bar_1m("BTC", bar(sunday, v=3.0))                # Sunday traded once, at 00:00
    out = store.clear_gap("BTC", sunday + MIN, sunday + DAY)  # and never again
    assert list(out) == ["5m", "10m", "15m", "30m", "1h", "4h", "1d", "1w"]
    for tf in ("5m", "10m", "15m", "30m", "1h", "4h", "1d"):   # each built from that one minute
        assert rows(out[tf]) == rows([bar(sunday, v=3.0)]), tf
    assert (out["1d"][0].t, out["1d"][0].v) == (sunday, 3.0)
    assert (out["1w"][0].t, out["1w"][0].v) == (utc("2025-03-24T00:00"), 2.0 + 4 * 2.0 + 3.0)
    assert store.series("BTC", "1M").current.t == first      # March ends on Monday the 31st


def test_gaps_older_than_two_days_are_forgotten():
    store = BarStore(["BTC"], venue=V)
    feed(store, [bar(T0), bar(T0 + 5 * MIN), bar(T0 + 2 * DAY)])
    assert store.gaps("BTC", 0) == [(T0 + MIN, T0 + 5 * MIN), (T0 + 6 * MIN, T0 + 2 * DAY)]
    store.on_bar_1m("BTC", bar(T0 + 2 * DAY + 6 * MIN))
    assert store.gaps("BTC", 0) == [(T0 + 6 * MIN, T0 + 2 * DAY), (T0 + 2 * DAY + MIN, T0 + 2 * DAY + 6 * MIN)]


# --- BarStore: seeding and the seam -------------------------------------------------------------

@pytest.mark.parametrize("tf", ["1w", "1M"])
def test_seed_refuses_weeks_and_months(tf):
    store = BarStore(["BTC"], venue=V)
    with pytest.raises(ValueError):
        store.seed("BTC", tf, [], T0)


def test_seed_takes_only_aligned_closed_bars_that_end_by_the_seam():
    store = BarStore(["BTC"], venue=V)
    U = T0
    good = [bar(U - 900 + k * 300) for k in range(3)]         # they end at U - 600, U - 300 and U
    offered = [good[0], bar(U - 900 + 60),                    # not aligned to 5m
               good[1], good[1],                              # a duplicate
               bar(U - 1200),                                 # older than the last accepted
               bar(U - 300, closed=False),                    # still forming
               bar(U - 300, src="okx"),                       # another venue
               bar(U - 300, o=math.nan),                      # malformed
               good[2],
               bar(U)]                                        # ends after the seam
    assert store.seed("BTC", "5m", offered, U) == 3
    assert [b.t for b in store.closed("BTC", "5m")] == [b.t for b in good]
    assert store.foreign == 1


def test_the_seam_makes_older_input_late():
    store = BarStore(["BTC"], venue=V)
    U = T0
    store.seed("BTC", "5m", [], U)
    store.seed("BTC", "1h", [], U - DAY)                      # the seam is the largest until
    assert store.on_trade("BTC", trade(U - 0.5)) == {}
    assert store.on_bar_1m("BTC", bar(U - MIN)) == {}
    assert (store.late_trades, store.late_bars) == (1, 1)
    assert store.on_bar_1m("BTC", bar(U))["1m"][0].t == U
    assert store.gaps("BTC", 0) == []


def test_minutes_missing_right_after_the_seam_are_a_gap_not_a_partial_period():
    store = BarStore(["BTC"], venue=V)
    U = T0
    store.seed("BTC", "1d", [], U)
    out = feed(store, [bar(U + i * MIN) for i in (2, 3, 4)])
    assert store.gaps("BTC", 0) == [(U, U + 2 * MIN)]
    assert [(b.t, b.v) for b in out["5m"]] == [(U, 3.0)]     # kept: everything before it is seeded


def test_seed_1d_builds_and_closes_whole_weeks_and_months_and_primes_the_rest():
    store = BarStore(["BTC"], venue=V)
    first = utc("2025-01-15T00:00")                           # a Wednesday in mid-January
    U = utc("2025-02-19T00:00")                               # a Wednesday: the seam
    days = [bar(first + i * DAY, o=100.0 + i, c=100.5 + i, v=1.0 + i) for i in range((U - first) // DAY)]
    assert store.seed("BTC", "1d", days, U) == len(days) == 35
    weeks = store.closed("BTC", "1w")
    assert [w.t for w in weeks] == [utc("2025-01-20T00:00") + k * WEEK for k in range(4)]   # Jan 13 week dropped
    mon = (weeks[0].t - first) // DAY
    assert (weeks[0].o, weeks[0].c, weeks[0].v) == (days[mon].o, days[mon + 6].c, sum(d.v for d in days[mon:mon + 7]))
    assert store.closed("BTC", "1M") == []                    # January started mid-month: dropped
    week = store.series("BTC", "1w").current                  # the week in progress holds the seeded Mon and Tue
    assert (week.t, week.closed, week.o, week.v) == (utc("2025-02-17T00:00"), False, days[-2].o,
                                                     days[-2].v + days[-1].v)
    month = store.series("BTC", "1M").current
    assert (month.t, month.o) == (utc("2025-02-01T00:00"), days[(utc("2025-02-01T00:00") - first) // DAY].o)
    out: dict = {}
    for d in range(5):                                        # Feb 19 .. Feb 23 from 1m bars, two minutes a day
        store.on_bar_1m("BTC", bar(U + d * DAY, v=2.0))
        out = store.on_bar_1m("BTC", bar(U + (d + 1) * DAY - MIN, v=3.0))
    (closed_week,) = out["1w"]
    assert (closed_week.t, closed_week.o) == (utc("2025-02-17T00:00"), days[-2].o)
    assert closed_week.v == days[-2].v + days[-1].v + 5 * 5.0
    assert [b.t for b in store.closed("BTC", "1d")][-6:] == [U - DAY] + [U + d * DAY for d in range(5)]


def test_a_week_and_a_month_close_on_the_first_minute_after_them_even_without_their_last_day():
    U = utc("2025-03-26T00:00")                               # a Wednesday; March 2025 ends on a Monday
    first = utc("2025-03-01T00:00")
    seeds = [bar(first + i * DAY) for i in range((U - first) // DAY)]

    def store_fed_until(days: int) -> BarStore:
        store = BarStore(["BTC"], venue=V)
        store.seed("BTC", "1d", seeds, U)
        for day in range(days):                               # two 1m bars a day from Wednesday on
            store.on_bar_1m("BTC", bar(U + day * DAY))
            store.on_bar_1m("BTC", bar(U + (day + 1) * DAY - MIN))
        return store

    weekly = store_fed_until(4)                               # Wednesday .. Saturday; no Sunday at all
    out = weekly.on_bar_1m("BTC", bar(utc("2025-03-31T00:00")))   # Monday March 31, 00:00
    assert [w.t for w in out["1w"]] == [utc("2025-03-24T00:00")]
    assert out["1w"][0].v == 2.0 + 4 * 2.0                    # Mon and Tue seeded, Wed .. Sat from 1m bars
    assert "1M" not in out and weekly.series("BTC", "1M").current.t == first
    monthly = store_fed_until(5)                              # .. Sunday March 30; no March 31 at all
    out = monthly.on_bar_1m("BTC", bar(utc("2025-04-01T00:00")))
    assert [(m.t, m.v) for m in out["1M"]] == [(first, 25 * 1.0 + 5 * 2.0)]
    assert monthly.gaps("BTC", 0)[-1] == (utc("2025-03-31T00:00"), utc("2025-04-01T00:00"))


def test_seed_1d_keeps_a_first_week_and_month_that_start_on_time():
    store = BarStore(["BTC"], venue=V)
    first = utc("2024-07-01T00:00")                           # a Monday and the first of July
    U = utc("2024-08-05T00:00")
    days = [bar(first + i * DAY) for i in range((U - first) // DAY)]
    assert store.seed("BTC", "1d", days, U) == 35
    assert [w.t for w in store.closed("BTC", "1w")] == [first + k * WEEK for k in range(5)]
    assert [(m.t, m.v) for m in store.closed("BTC", "1M")] == [(first, 31.0)]
    assert store.series("BTC", "1w").current is None          # Sunday Aug 4 completed the last week
    assert store.series("BTC", "1M").current.t == utc("2024-08-01T00:00")
    short = BarStore(["BTC"], venue=V)                        # the last day before the seam is missing
    short.seed("BTC", "1d", days[:-1], U)
    assert [w.t for w in short.closed("BTC", "1w")][-1] == first + 4 * WEEK   # the period ended at the seam


# --- the invariants (6.1) -----------------------------------------------------------------------

HIST_START = utc("2025-01-15T00:00")       # a Wednesday in mid-January
SEAM = utc("2025-02-19T00:00")             # a Wednesday in mid-February
HIST_DAYS = 48                              # to Monday 2025-03-03 23:59: that week and March stay open


def sparse_minutes(days: int) -> list[int]:
    """Minute offsets of three busy hours a day (00:00, 10:00 and 23:00 UTC): every day opens and closes
    on time, the hours between are missing, and the history stays small enough to be fast."""
    return [d * 1440 + hour * 60 + m for d in range(days) for hour in (0, 10, 23) for m in range(60)]


def test_feeding_1m_bars_matches_resample_from_a_mid_period_start():
    start = T0 + 7 * HOUR + 13 * MIN                          # mid-period for every derived timeframe
    hist = walk(start, [m for m in range(3 * 1440) if m % 997 not in (5, 6, 7)], seed=11)
    store = BarStore(["BTC"], venue=V, maxlen=BIG)
    feed(store, hist)
    for tf in TIMEFRAMES:
        assert rows(store.closed("BTC", tf)) == rows(resample(hist, tf)), tf
    assert len(store.closed("BTC", "1d")) == 2 and store.closed("BTC", "1d")[0].t == T0 + DAY


def test_feeding_1m_bars_matches_resample_over_weeks_and_months():
    hist = walk(HIST_START, sparse_minutes(HIST_DAYS), seed=5)
    store = BarStore(["BTC"], venue=V, maxlen=BIG)
    feed(store, hist)
    for tf in TIMEFRAMES:
        assert rows(store.closed("BTC", tf)) == rows(resample(hist, tf)), tf
    assert [w.t for w in store.closed("BTC", "1w")] == [utc("2025-01-20T00:00") + k * WEEK for k in range(6)]
    assert [m.t for m in store.closed("BTC", "1M")] == [utc("2025-02-01T00:00")]


def test_seeding_up_to_the_seam_then_feeding_matches_feeding_everything():
    hist = walk(HIST_START, sparse_minutes(HIST_DAYS), seed=5)
    full = BarStore(["BTC"], venue=V, maxlen=BIG)
    feed(full, hist)
    seeded = BarStore(["BTC"], venue=V, maxlen=BIG)
    before = [b for b in hist if b.t < SEAM]
    for tf in ("5m", "15m", "30m", "1h", "4h", "1d"):
        seeds = resample(before, tf)
        assert seeds and all(tf_end(b.t, tf) <= SEAM for b in seeds)
        assert seeded.seed("BTC", tf, seeds, SEAM) == len(seeds)
    ten = resample(seeded.closed("BTC", "5m"), "10m")         # the engine makes 10m from the seeded 5m
    assert seeded.seed("BTC", "10m", ten, SEAM) == len(ten)
    assert len(seeded.closed("BTC", "1w")) == 4               # built by seed("1d")
    week = seeded.series("BTC", "1w").current
    assert (week.t, week.closed) == (utc("2025-02-17T00:00"), False)
    feed(seeded, [b for b in hist if b.t >= SEAM])
    for tf in TIMEFRAMES:
        want = [b for b in full.closed("BTC", tf) if tf != "1m" or b.t >= SEAM]
        assert rows(seeded.closed("BTC", tf)) == rows(want), tf
    assert len(seeded.closed("BTC", "1w")) == 6 and len(seeded.closed("BTC", "1M")) == 1
