"""charts.py: the desk chart and the equity chart as PNG bytes (Figure + Agg canvas, never pyplot).

The rendered figure is inspected through gids on its artists (panel:BTC, candles, ema20,
entries:long, exits:win, position:stop, equity:base ...), so the tests check what is drawn,
not only that some PNG came out.
"""
from __future__ import annotations

import ast
import itertools
import math
import os
import re
import struct
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ctmc.perps import charts
from ctmc.perps.models import Bar, ClosedTrade, Position

ROOT = Path(__file__).parents[1]
PNG = b"\x89PNG\r\n\x1a\n"
TZ = "America/Los_Angeles"
NOW = 1736971200            # 2025-01-15 20:00 UTC = 12:00 PST
SUMMER = 1752606000         # 2025-07-15 19:00 UTC = 12:00 PDT
DAY = 86400


@pytest.fixture(scope="module", autouse=True)
def _matplotlib_cache_in_tmp(tmp_path_factory):
    """matplotlib keeps a font cache; when these tests are the first to load it, it goes under
    pytest's temporary folder instead of the home directory."""
    if "matplotlib" in sys.modules:
        yield
        return
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("MPLCONFIGDIR", str(tmp_path_factory.mktemp("mplconfig")))
        yield


def candles(base: float, n: int, end: int = NOW, tf: int = 900) -> list[Bar]:
    """n closed bars ending at `end`: a smooth made-up wave (deterministic, no randomness)."""
    out = []
    for i in range(n):
        mid = base * (1 + 0.01 * math.sin(i / 7))
        o, c = mid * (1 - 0.001 * math.cos(i)), mid * (1 + 0.001 * math.cos(i))
        out.append(Bar(end - (n - i) * tf, o, max(o, c) * 1.0015, min(o, c) * 0.9985, c, 100.0 + i, 40.0, 10 + i))
    return out


def closed(symbol, side, opened, closed_at, entry, exit_, net, partial=False):
    return ClosedTrade(id=f"{symbol}-{opened}", variant="base", symbol=symbol, side=side, opened_at=opened,
                       closed_at=closed_at, entry=entry, exit=exit_, qty=0.01, leverage=10, margin=100.0,
                       gross=net + 1.0, fees=1.0, funding=0.0, net=net, r_multiple=None,
                       reason="stop_trail", partial=partial)


def position(symbol, side, opened, entry, stop):
    return Position(id=f"{symbol}-open", variant="base", symbol=symbol, side=side, opened_at=opened, entry=entry,
                    qty=0.01, leverage=10, margin=100.0, stop=stop, initial_stop=stop, liq_price=entry * 0.9,
                    r_usd=10.0, r_dist=abs(entry - stop))


def equity(days: int = 8) -> dict[str, list[tuple[float, float]]]:
    hours = days * 24
    return {"base": [(NOW - hours * 3600 + i * 3600, 1000.0 + 5 * math.sin(i / 10) + i * 0.05) for i in range(hours + 1)],
            "strict": [(NOW - hours * 3600 + i * 3600, 1000.0 - i * 0.02) for i in range(hours + 1)]}


def profit(*names: str) -> dict[str, list[tuple[float, float]]]:
    """What each account made over the last week, hour by hour: one up, one down, and so on."""
    return {name: [(NOW - 7 * DAY + i * 3600, (-1) ** k * i * (0.6 + 0.2 * k)) for i in range(7 * 24 + 1)]
            for k, name in enumerate(names or ("Base", "Long holds"))}


def desk_inputs():
    bars = {"BTC": candles(97000.0, 120), "ETH": candles(3300.0, 120), "SOL": candles(187.0, 120)}
    trades = [closed("BTC", "long", NOW - 20 * 3600, NOW - 18 * 3600, 96500.0, 97400.0, 18.4),
              closed("ETH", "short", NOW - 10 * 3600, NOW - 9 * 3600, 3290.0, 3310.0, -9.8),
              closed("SOL", "long", NOW - 40 * 3600, NOW - 5 * 3600, 185.0, 188.0, 4.1)]   # entered before the window
    positions = [position("SOL", "long", NOW - 2 * 3600, 187.4, 184.9)]
    return bars, trades, positions, profit()


def png_size(data: bytes) -> tuple[int, int]:
    assert isinstance(data, bytes) and data[:8] == PNG
    return struct.unpack(">II", data[16:24])


def x(ts: float) -> float:
    from matplotlib import dates
    return dates.date2num(datetime.fromtimestamp(ts, timezone.utc))


def figure(*args, **kw):
    fig = charts._desk_figure(*args, **kw)
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    FigureCanvasAgg(fig).draw()
    return fig


def panel(fig, gid):
    return next(ax for ax in fig.axes if ax.get_gid() == gid)


def drawn(ax, gid):
    return [a for a in ax.get_children() if a.get_gid() == gid]


def test_desk_chart_is_a_portrait_png():
    data = charts.desk_chart(*desk_inputs(), NOW, TZ, "CTMC Desk · Paper")
    assert png_size(data) == (1280, 1600)


def test_desk_chart_with_nothing_to_draw_is_none():
    assert charts.desk_chart({}, [], [], {}, NOW, TZ, "Desk") is None
    assert charts.desk_chart({"BTC": []}, [], [], {"Base": []}, NOW, TZ, "Desk") is None
    stale = {"BTC": candles(97000.0, 20, end=NOW - 3 * DAY)}             # nothing inside the last 24 hours
    assert charts.desk_chart(stale, [], [], {"Base": [(NOW - 30 * DAY, 10.0)]}, NOW, TZ, "Desk") is None
    assert charts.desk_chart(*desk_inputs(), float("nan"), TZ, "Desk") is None


def test_equity_chart():
    assert png_size(charts.equity_chart(equity(), "Books", TZ))[0] == 1280
    assert png_size(charts.equity_chart({"base": [(NOW, 1000.0)]}, "One point", TZ))[0] == 1280
    assert charts.equity_chart({}, "Books", TZ) is None
    assert charts.equity_chart({"base": []}, "Books", TZ) is None
    assert charts.equity_chart({"base": [(NOW, float("nan")), (NOW + 60, float("inf")), ("x", 1.0)]}, "Books", TZ) is None


def test_desk_panels_show_the_window_with_emas_marks_and_position_lines():
    from matplotlib.colors import to_rgba
    bars, trades, positions, eq = desk_inputs()
    fig = figure(bars, trades, positions, eq, NOW, TZ, "Desk")
    assert [ax.get_gid() for ax in fig.axes] == ["panel:BTC", "panel:ETH", "panel:SOL", "panel:profit"]

    btc = panel(fig, "panel:BTC")
    (bodies,) = drawn(btc, "candles")
    assert len(bodies.get_paths()) == 96                     # the last 24 h of the 30 h of 15m bars given
    lo, hi = btc.get_xlim()
    assert lo == pytest.approx(x(NOW - DAY)) and hi == pytest.approx(x(NOW))
    (ema20,) = drawn(btc, "ema20")
    (ema50,) = drawn(btc, "ema50")
    assert len(ema20.get_xdata()) == 96                      # settled on the bars before the window
    assert len(ema50.get_xdata()) == 120 - 49                # an EMA50 needs 50 closes: none before that
    (longs,) = drawn(btc, "entries:long")
    (wins,) = drawn(btc, "exits:win")
    assert len(longs.get_offsets()) == 1 and len(wins.get_offsets()) == 1
    assert tuple(wins.get_facecolor()[0]) == pytest.approx(to_rgba(charts.UP))
    assert not drawn(btc, "exits:loss") and not drawn(btc, "position:entry")

    eth = panel(fig, "panel:ETH")
    (shorts,) = drawn(eth, "entries:short")
    (losses,) = drawn(eth, "exits:loss")
    assert len(shorts.get_offsets()) == 1
    assert tuple(losses.get_facecolor()[0]) == pytest.approx(to_rgba(charts.DOWN))

    sol = panel(fig, "panel:SOL")
    (entry_line,) = drawn(sol, "position:entry")
    (stop_line,) = drawn(sol, "position:stop")
    assert list(entry_line.get_ydata()) == [187.4, 187.4] and entry_line.get_linestyle() == "--"
    assert list(stop_line.get_ydata()) == [184.9, 184.9] and stop_line.get_linestyle() == "--"
    lo, hi = sol.get_ylim()
    assert lo < 184.9 < 187.4 < hi                           # the stop stays in view
    (sol_longs,) = drawn(sol, "entries:long")                # the open position, not the trade entered earlier
    assert len(sol_longs.get_offsets()) == 1
    texts = [t.get_text() for t in sol.texts]
    assert any("187.40" in t for t in texts) and any("184.90" in t for t in texts)


def test_the_bottom_panel_shows_what_every_account_made_over_seven_days():
    bars, trades, positions, _ = desk_inputs()
    made = profit() | {"Older": [(NOW - 8 * DAY, 5.0)]}                      # nothing inside the week: no line
    fig = figure(bars, trades, positions, made, NOW, TZ, "Desk")
    ax = panel(fig, "panel:profit")
    assert ax.get_title(loc="left") == "Paper profit by book · last 7 days"
    lines = {line.get_gid(): line for line in ax.get_lines() if (line.get_gid() or "").startswith("profit:")}
    assert set(lines) == {"profit:Base", "profit:Long holds"}
    xs = lines["profit:Base"].get_xdata()
    assert min(xs) >= x(NOW - 7 * DAY) - 1e-9 and max(xs) <= x(NOW) + 1e-9
    assert [t.get_text() for t in ax.get_legend().get_texts()] == ["Base  +\\$101", "Long holds  -\\$134"]
    (zero,) = drawn(ax, "zero")
    assert list(zero.get_ydata()) == [0, 0]                                  # above it a book is up, below it down
    lo, hi = ax.get_ylim()
    assert lo < -134.4 and hi > 100.8
    assert "\\$0" in [t.get_text() for t in price_labels(ax)]


@pytest.mark.parametrize("names", [("Base",), ("Base", "Long holds", "Long holds 1h", "Follow the buyers"),
                                   tuple(f"Book number {i}" for i in range(9))], ids=["one", "four", "nine"])
def test_the_names_of_the_accounts_stand_over_their_panel_never_on_a_line(names):
    """The box of names used to cover the panel, and with every book in it ran out of the picture."""
    fig = figure(*week_of_two_books()[:3], profit(*names), NOW, TZ, "CTMC Desk · Paper", hours=168)
    ax, renderer = panel(fig, "panel:profit"), fig.canvas.get_renderer()
    frame, box = ax.get_window_extent(renderer), ax.get_legend().get_window_extent(renderer)
    title = ax._left_title.get_window_extent(renderer)
    assert frame.y1 <= box.y0 and box.y1 <= title.y0 + 1 and box.x1 <= 1280
    assert frame.height >= 80
    assert len(ax.get_legend().get_texts()) == len(names)
    boxes = shown_texts(fig)
    assert not [(a, b) for (a, x), (b, y) in itertools.combinations(boxes.items(), 2)
                if x.padded(-1).overlaps(y.padded(-1))]


@pytest.mark.parametrize("way", [1, -1], ids=["every account up", "every account down"])
def test_the_zero_line_keeps_its_label_when_every_account_is_on_the_same_side(way):
    made = {name: [(NOW - 7 * DAY + i * 3600, way * i * (k + 1.0)) for i in range(7 * 24 + 1)]
            for k, name in enumerate(("Base", "Long holds"))}
    fig = figure(*week_of_two_books()[:3], made, NOW, TZ, "Desk", hours=168)       # the shortest panel there is
    fig.canvas.draw()
    assert "\\$0" in [t.get_text() for t in price_labels(panel(fig, "panel:profit"))]


@pytest.mark.parametrize("now, abbrev", [(NOW, "PST"), (SUMMER, "PDT")])
def test_time_axis_is_in_the_given_timezone(now, abbrev):
    from matplotlib import dates
    fig = figure({"BTC": candles(97000.0, 120, end=now)}, [], [], {}, now, TZ, "Desk")
    ax = panel(fig, "panel:BTC")
    lo, hi = ax.get_xlim()
    inside = lambda v: lo - 1e-7 <= v <= hi + 1e-7                         # noqa: E731 (a tick on the edge counts)
    ticks = [t for t in ax.get_xticks() if inside(t)]
    local = [dates.num2date(t, tz=ZoneInfo(TZ)) for t in ticks]
    assert len(local) >= 6
    assert all(d.minute == 0 and d.hour % 3 == 0 for d in local)          # whole local hours, not UTC ones
    labels = [lab.get_text() for lab in ax.get_xticklabels() if inside(lab.get_position()[0])]
    assert labels == [d.strftime("%H:%M") for d in local]
    assert labels[-1] == "12:00"                                           # now is noon in Los Angeles
    assert abbrev in ax.get_xlabel()


def x_labels(ax) -> list[str]:
    lo, hi = ax.get_xlim()
    return [lab.get_text() for lab in ax.get_xticklabels() if lo - 1e-7 <= lab.get_position()[0] <= hi + 1e-7]


def price_labels(ax) -> list:
    """The price-scale labels drawn inside the panel's range, empty ones left out."""
    lo, hi = ax.get_ylim()
    return [t for t in ax.yaxis.get_majorticklabels() if t.get_visible() and t.get_text().strip()
            and lo <= t.get_position()[1] <= hi]


def test_chart_dates_read_like_the_report_weekday_month_day_in_the_given_timezone():
    """One date style everywhere, US order in Pacific time: Wed Jan 15, never 15 Jan or Jan 09."""
    fig = figure(*desk_inputs(), NOW, TZ, "Desk")
    assert "Wed Jan 15 12:00 PST" in [t.get_text() for t in fig.texts]
    assert x_labels(panel(fig, "panel:profit")) == ["Thu Jan 9", "Fri Jan 10", "Sat Jan 11", "Sun Jan 12",
                                                    "Mon Jan 13", "Tue Jan 14", "Wed Jan 15"]
    week = figure({"BTC": candles(97000.0, 600)}, [], [], {}, NOW, TZ, "Desk", hours=120)
    labels = x_labels(panel(week, "panel:BTC"))
    assert len(labels) >= 4 and all(re.fullmatch(r"(Sun|Mon|Tue|Wed|Thu|Fri|Sat) Jan \d{1,2}", s) for s in labels)


def test_the_last_price_tag_never_covers_a_price_label():
    bars = {sym: candles(base, 120) for sym, base in (("BTC", 97000.0), ("ETH", 3300.0), ("SOL", 187.0))}
    for sym, round_px in (("BTC", 96000.0), ("ETH", 3280.0), ("SOL", 186.0)):   # a close right on a scale step
        last = bars[sym][-1]
        bars[sym][-1] = Bar(last.t, round_px * 1.001, round_px * 1.002, round_px * 0.999, round_px, last.v)
    fig = figure(bars, [], [], profit(), NOW, TZ, "Desk")
    renderer = fig.canvas.get_renderer()
    for sym in bars:
        ax = panel(fig, f"panel:{sym}")
        (tag,) = [t for t in ax.texts if t.get_gid() == "last-price"]
        box = tag.get_bbox_patch().get_window_extent(renderer)
        shown = price_labels(ax)
        assert len(shown) >= 3, sym
        assert not any(label.get_window_extent(renderer).overlaps(box) for label in shown), sym


@pytest.mark.parametrize("gid, room", [("panel:BTC", 60), ("panel:ETH", 60), ("panel:SOL", 60),
                                       ("panel:profit", 40)])     # the short profit panel: round levels first
def test_price_scales_keep_a_few_well_spaced_labels_for_a_phone(gid, room):
    fig = figure(*desk_inputs(), NOW, TZ, "Desk")
    renderer = fig.canvas.get_renderer()
    ax = panel(fig, gid)
    ys = sorted(label.get_window_extent(renderer).y0 for label in price_labels(ax))
    assert 3 <= len(ys) <= 5
    assert min(b - a for a, b in zip(ys, ys[1:])) >= room                # pixels at 1280 x 1600


@pytest.mark.parametrize("lo, hi, height, step", [(95_700.0, 98_900.0, 280.0, 1000.0),   # BTC: 96,000 97,000 98,000
                                                  (919.0, 1118.0, 187.0, 50.0),         # equity: 950 1,000 1,050 1,100
                                                  (909.0, 1126.3, 187.0, 50.0),         # ... 43 px apart, not 960 1,020
                                                  (3_355.0, 3_515.0, 280.0, 50.0)])
def test_the_price_scale_prefers_round_levels(lo, hi, height, step):
    ticks = charts._scale_ticks(lo, hi, height)
    assert 3 <= len(ticks) <= 5
    assert all(abs(t / step - round(t / step)) < 1e-9 for t in ticks)
    assert (ticks[1] - ticks[0]) / (hi - lo) * height >= charts.SCALE_MIN_PX


def test_the_price_scale_does_not_count_the_level_under_the_last_price_tag():
    ticks = charts._scale_ticks(180.0, 200.0, 280.0, avoid=196.0, clear_px=33.0)
    shown = [t for t in ticks if abs(t - 196.0) / 20.0 * 280.0 >= 33.0]
    assert len(shown) >= 3 and len(ticks) - len(shown) <= 1


def position_texts(ax) -> list:
    return [t for t in ax.texts if t.get_gid() == "position:text"]


def shown_texts(fig) -> dict[str, object]:
    """Every text a reader sees, by where it stands: its box in pixels (tick labels outside the view left out)."""
    from matplotlib.text import Text
    renderer = fig.canvas.get_renderer()
    out = {}
    hidden = set()
    for ax in fig.axes:
        for axis, (lo, hi), k in ((ax.xaxis, ax.get_xlim(), 0), (ax.yaxis, ax.get_ylim(), 1)):
            for lab in axis.get_majorticklabels() + axis.get_minorticklabels():
                if not lab.get_visible() or not lo - 1e-9 <= lab.get_position()[k] <= hi + 1e-9:
                    hidden.add(id(lab))
    for n, t in enumerate(fig.findobj(Text)):
        if t.get_visible() and t.get_text().strip() and id(t) not in hidden:
            out[f"{n}: {t.get_text()}"] = t.get_window_extent(renderer)
    return out


def test_an_open_position_is_named_on_its_panels_title_row_in_its_lines_colors():
    """Entry and stop used to be printed inside the panel, over the oldest candles and, in a short panel, over the
    coin's own title. They stand right of the title now, so no text covers a candle."""
    fig = figure({"ETH": candles(3300.0, 120)}, [], [position("ETH", "short", NOW - 3600, 3300.0, 3341.0)], {}, NOW,
                 TZ, "Desk")
    ax = panel(fig, "panel:ETH")
    renderer = fig.canvas.get_renderer()
    entry, stop = sorted(position_texts(ax), key=lambda t: t.get_window_extent(renderer).x0)
    assert (entry.get_text().strip(" ·"), stop.get_text().strip(" ·")) == ("short 3,300.00", "stop 3,341.00")
    assert (entry.get_color(), stop.get_color()) == (charts.ENTRY_LINE, charts.STOP_LINE)
    frame, title = ax.get_window_extent(renderer), ax._left_title.get_window_extent(renderer)
    a, b = entry.get_window_extent(renderer), stop.get_window_extent(renderer)
    assert title.x1 + 12 <= a.x0 and a.x1 <= b.x0 + 1
    assert all(frame.y1 <= box.y0 and box.y1 <= title.y1 + 2 for box in (a, b))      # beside the title, not under it
    (stamp,) = [t for t in fig.texts if "PST" in t.get_text()]
    assert b.x1 == pytest.approx(stamp.get_window_extent(renderer).x1, abs=2)        # flush with the date above


def test_an_entry_without_a_usable_stop_is_named_without_one():
    """A damaged stop (0) draws no stop line and prints no stop."""
    fig = figure({"ETH": candles(3300.0, 120)}, [], [position("ETH", "long", NOW - 3600, 3300.0, 0.0)], {}, NOW, TZ,
                 "Desk")
    ax = panel(fig, "panel:ETH")
    assert not drawn(ax, "position:stop")
    assert [t.get_text() for t in position_texts(ax)] == ["long 3,300.00"]


def test_a_coin_held_more_than_twice_names_two_positions_and_counts_the_rest():
    held = [position("ETH", "long", NOW - 3600 * k, 3300.0 + k, 3240.0 + k) for k in (3, 2, 1)]
    ax = panel(figure({"ETH": candles(3300.0, 120)}, [], held, {}, NOW, TZ, "Desk"), "panel:ETH")
    texts = " ".join(t.get_text() for t in position_texts(ax))
    assert "3,303.00" in texts and "3,302.00" in texts and "3,301.00" not in texts and "+1" in texts
    assert len(drawn(ax, "position:entry")) == 3                             # every line is still drawn


def week_of_two_books():
    """Six coins over a week of 1h candles, each held by both long-hold books, with the longest labels there are."""
    bases = {"FARTCOIN": 0.31234, "kPEPE": 0.012345, "TRUMP": 0.7507, "HYPE": 69.518, "BTC": 105324.0, "ETH": 3300.0}
    bars = {sym: candles(px, 240, tf=3600) for sym, px in bases.items()}
    held = [position(sym, "short", NOW - k * 7200, px * (1 + 0.002 * k), px * (1.05 + 0.002 * k))
            for sym, px in bases.items() for k in (1, 2)]
    return bars, [], held, profit("Long holds", "Long holds 1h")


@pytest.mark.parametrize("font", ["DejaVu Sans", None])                      # the image's font, and this machine's
def test_no_text_covers_another_with_six_coins_held_by_two_books(font):
    import matplotlib
    with matplotlib.rc_context({"font.family": [font]} if font else {}):
        fig = figure(*week_of_two_books(), NOW, TZ, "CTMC Desk · Paper", hours=168)
        boxes = shown_texts(fig)
    assert sum("stop 0.0" in text for text in boxes) == 2                    # both kPEPE stops are in the picture
    clashes = [(a, b) for (a, x), (b, y) in itertools.combinations(boxes.items(), 2)
               if x.padded(-1).overlaps(y.padded(-1))]                       # pieces of one row may touch
    assert not clashes
    assert all(0 <= box.x0 and box.x1 <= 1280 and 0 <= box.y0 and box.y1 <= 1600 for box in boxes.values())


def test_six_panels_use_the_page_for_candles_not_for_gaps():
    fig = figure(*week_of_two_books(), NOW, TZ, "Desk", hours=168)
    renderer = fig.canvas.get_renderer()
    frames = [ax.get_window_extent(renderer) for ax in fig.axes]
    assert len(frames) == 7 and all(frame.height >= 140 for frame in frames[:6])     # was 107 px with 105 px gaps
    for ax in fig.axes[:6]:
        ys = sorted(label.get_window_extent(renderer).y0 for label in price_labels(ax))
        assert ys and all(b - a >= charts.SCALE_MIN_PX for a, b in zip(ys, ys[1:])), ax.get_gid()


@pytest.mark.parametrize("last", [1.03, 0.97])
def test_the_last_price_tag_stays_beside_its_own_panel(last):
    """A close at the week's high or low used to push its tag out of the panel, into the title row's height."""
    bars = week_of_two_books()[0]
    for sym, series in bars.items():
        px = series[-1].c * last
        series[-1] = Bar(series[-1].t, series[-1].o, max(series[-1].o, px), min(series[-1].o, px), px, 100.0, 40.0, 10)
    fig = figure(bars, [], [], {}, NOW, TZ, "Desk", hours=168)
    renderer = fig.canvas.get_renderer()
    for sym in bars:
        ax = panel(fig, f"panel:{sym}")
        (tag,) = [t for t in ax.texts if t.get_gid() == "last-price"]
        box, frame = tag.get_bbox_patch().get_window_extent(renderer), ax.get_window_extent(renderer)
        assert frame.y0 - 1 <= box.y0 and box.y1 <= frame.y1 + 1, sym


@pytest.mark.parametrize("hours, tf, says", [(8, 300, "8h"), (24, 900, "24h"), (168, 3600, "7d"), (60, 3600, "2.5d")])
def test_the_title_says_the_window_in_days_from_two_days_on(hours, tf, says):
    fig = figure({"BTC": candles(97000.0, 700, tf=tf)}, [], [], {}, NOW, TZ, "Desk", hours=hours)
    assert re.fullmatch(r"BTC \d+[mh] · [\d,]+ · [+-]\d+\.\d\d% " + re.escape(says),
                        panel(fig, "panel:BTC").get_title(loc="left"))


def test_a_symbol_without_recent_bars_gets_a_note_not_a_blank():
    fig = figure({"BTC": candles(97000.0, 120), "SOL": []}, [], [], {}, NOW, TZ, "Desk")
    sol = panel(fig, "panel:SOL")
    assert any("no" in t.get_text() and "bars" in t.get_text() for t in sol.texts)
    assert not drawn(sol, "candles")
    made = panel(fig, "panel:profit")
    assert any("no results" in t.get_text() for t in made.texts)


def test_desk_chart_hours_setting_and_long_histories():
    fig = figure({"BTC": candles(97000.0, 2000)}, [], [], {}, NOW, TZ, "Desk", hours=6)
    (bodies,) = drawn(panel(fig, "panel:BTC"), "candles")
    assert len(bodies.get_paths()) == 24


def test_desk_chart_shrugs_off_bad_numbers_and_odd_text():
    bars, trades, positions, eq = desk_inputs()
    bars["BTC"] = bars["BTC"] + [Bar(NOW - 300, float("nan"), 1.0, 1.0, 1.0, 1.0),
                                 Bar(NOW - 200, -5.0, 1.0, -6.0, 1.0, 1.0),
                                 Bar(NOW + 900, 97000.0, 97100.0, 96900.0, 97050.0, 1.0)]   # from the future
    trades = trades + [closed("BTC", "long", NOW - 3600, NOW - 1800, float("nan"), 97000.0, float("nan")),
                       closed("BTC", "sideways", NOW - 3600, NOW - 1800, 97000.0, 97000.0, 1.0)]
    positions = positions + [position("BTC", "long", NOW - 600, 0.0, float("inf")), position("DOGE", "long", NOW, 0.1, 0.09)]
    eq["night"] = [(NOW - 3600, float("nan")), (NOW, 1000.0)]
    for title, tz in (("Desk +$18.40 / -$9.80 \x07", TZ), ("Desk", "Mars/Olympus_Mons"), ("x" * 500, "")):
        assert png_size(charts.desk_chart(bars, trades, positions, eq, NOW, tz, title)) == (1280, 1600)
    fig = figure(bars, trades, positions, eq, NOW, "Mars/Olympus_Mons", "Desk")
    assert "UTC" in panel(fig, "panel:SOL").get_xlabel()
    (bodies,) = drawn(panel(fig, "panel:BTC"), "candles")
    assert len(bodies.get_paths()) == 96


def test_marks_for_one_panel():
    trades = [
        closed("BTC", "long", NOW - 5 * 3600, NOW - 4 * 3600, 97000.0, 97500.0, 12.0),
        closed("BTC", "short", NOW - 3 * 3600, NOW - 2 * 3600, 97600.0, 97700.0, -8.0),
        closed("BTC", "long", NOW - 30 * 3600, NOW - 3600, 96000.0, 97100.0, 30.0),          # entered before the window
        closed("BTC", "long", NOW - 6 * 3600, NOW - 5.5 * 3600, 97100.0, 97300.0, 2.0, partial=True),
        closed("BTC", "long", NOW - 6 * 3600, NOW - 5 * 3600, 97100.0, 97400.0, 3.0),        # same position: one entry
        closed("BTC", "long", NOW - 7 * 3600, NOW - 6.5 * 3600, 97200.0, 97000.0, float("nan")),   # net unknown
        closed("BTC", "long", NOW - 1800, NOW + 1800, 97000.0, 97100.0, 1.0),                # closes after now
        closed("ETH", "long", NOW - 3600, NOW - 1800, 3300.0, 3310.0, 1.0),                  # another symbol
    ]
    positions = [position("BTC", "short", NOW - 1800, 97200.0, 97900.0),
                 position("BTC", "long", NOW - 40 * 3600, 95000.0, 94000.0),                 # opened before the window
                 position("ETH", "long", NOW - 1800, 3300.0, 3250.0)]
    m = charts.marks("BTC", trades, positions, NOW - DAY, NOW)
    assert m["entries"] == [(NOW - 7 * 3600, 97200.0, "long"), (NOW - 6 * 3600, 97100.0, "long"),
                            (NOW - 5 * 3600, 97000.0, "long"), (NOW - 3 * 3600, 97600.0, "short"),
                            (NOW - 1800, 97000.0, "long"), (NOW - 1800, 97200.0, "short")]
    assert m["exits"] == [(NOW - 6.5 * 3600, 97000.0, "unknown"), (NOW - 5.5 * 3600, 97300.0, "win"),
                          (NOW - 5 * 3600, 97400.0, "win"), (NOW - 4 * 3600, 97500.0, "win"),
                          (NOW - 2 * 3600, 97700.0, "loss"), (NOW - 3600, 97100.0, "win")]
    assert m["lines"] == [("short", 97200.0, 97900.0), ("long", 95000.0, 94000.0)]
    assert charts.marks("SOL", trades, positions, NOW - DAY, NOW) == {"entries": [], "exits": [], "lines": []}


def test_price_labels_use_thousands_separators():
    assert charts.price_label("BTC", 97450.4) == "97,450"
    assert charts.price_label("ETH", 3512.456) == "3,512.46"
    assert charts.price_label("SOL", 187.4) == "187.40"
    assert charts.price_label("WIF", 1234.5) == "1,234.50000"
    assert charts.price_label("WIF", 2.345678) == "2.34568"
    assert charts.price_label("BONK", 0.00002345) == "0.00002345"
    assert charts.price_label("BTC", float("nan")) == "n/a" and charts.price_label("BTC", None) == "n/a"


def test_same_inputs_give_the_same_png():
    assert charts.desk_chart(*desk_inputs(), NOW, TZ, "Desk") == charts.desk_chart(*desk_inputs(), NOW, TZ, "Desk")


def test_without_matplotlib_there_is_no_chart(monkeypatch):
    for name in ("matplotlib", "matplotlib.figure", "matplotlib.dates", "matplotlib.backends",
                 "matplotlib.backends.backend_agg", "matplotlib.collections", "matplotlib.lines", "matplotlib.ticker"):
        monkeypatch.setitem(sys.modules, name, None)
    assert charts.desk_chart(*desk_inputs(), NOW, TZ, "Desk") is None
    assert charts.equity_chart(equity(), "Books", TZ) is None


def test_charts_never_imports_pyplot(tmp_path):
    tree = ast.parse((ROOT / "ctmc" / "perps" / "charts.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any("pyplot" in a.name or "pylab" in a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert "pyplot" not in (node.module or "") and "pylab" not in (node.module or "")
            assert not any(a.name in ("pyplot", "pylab") for a in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert "matplotlib.pyplot" not in node.value                   # no import_module("matplotlib.pyplot")
    # and in a fresh interpreter, rendering both charts leaves pyplot unloaded
    code = (
        "import sys\n"
        "from ctmc.perps import charts\n"
        "from ctmc.perps.models import Bar\n"
        f"now = {NOW}\n"
        "bars = {'BTC': [Bar(now - 900 * (60 - i), 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 1.0) for i in range(60)]}\n"
        "eq = {'base': [(now - 3600, 1000.0), (now, 1001.0)]}\n"
        "a = charts.desk_chart(bars, [], [], eq, now, 'UTC', 'x')\n"
        "b = charts.equity_chart(eq, 'x', 'UTC')\n"
        "print(a[:4] == b'\\x89PNG', b[:4] == b'\\x89PNG', 'matplotlib.pyplot' in sys.modules)\n"
    )
    env = dict(os.environ, MPLCONFIGDIR=str(tmp_path / "mpl"),
               PYTHONPATH=os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]))
    env.pop("MPLBACKEND", None)
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["True", "True", "False"]
