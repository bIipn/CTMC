"""Desk and equity charts as PNG bytes, drawn with matplotlib's object API (Figure + Agg canvas).

Never pyplot: pyplot keeps global figure state, wants a display backend and leaks figures in a
long-running process. A Figure on an Agg canvas is an ordinary object, cleared after rendering.
matplotlib itself is optional: without it, or with nothing to draw, both functions return None
and the desk report goes out as text.

The desk chart is made for a phone: portrait 1280 x 1600 px, dark, large type, one candle panel
per symbol (EMA20/EMA50, entry and exit markers, open positions' entry and stop as dashed lines)
and what each account made at the bottom, with times in the owner's timezone. Every number drawn is
checked first (finite, positive where a price must be) and every text is cleaned, because a chart
must never be the thing that breaks the hourly report.
"""
from __future__ import annotations

import io
import logging
import math
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Sequence
from zoneinfo import ZoneInfo

from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.models import Bar, ClosedTrade, Position

log = logging.getLogger(__name__)

WIDTH_IN, HEIGHT_IN, DPI = 12.8, 16.0, 100       # 1280 x 1600 px
EQUITY_SIZE_IN = (12.8, 8.0)                      # 1280 x 800 px
PROFIT_DAYS = 7.0
DAY_S = 86400.0
EMA_FAST, EMA_SLOW = 20, 50
EMA_WARMUP_BARS = 250            # bars before the window that settle the EMAs (bounded work)
MAX_LINE_POINTS = 1500           # an account's curve is thinned to about this many points
MAX_PANELS = 6                   # candle panels that still read on a phone; config allows 3 symbols
TITLE_GAP_PX = 56                # room between two candle panels: the next one's title row
PANEL_GAP_PX = 105               # room under the last one: its times, "time (PST)" and the profit panel's title
NAMES_A_ROW, NAME_ROW_PT = 4, 18 # the accounts' names between that title and the profit panel
LEFT, RIGHT, TOP, BOTTOM = 0.045, 0.885, 0.885, 0.045      # the right margin holds the price scale
SCALE_GAP_PX = 60                # comfortable room between two price-scale labels (a label is ~20 px tall)
SCALE_MIN_PX = 40                # never closer than this (a label's height of air)
SCALE_LABELS = 4                 # labels a 280 px panel reads best with (up to 5 when nothing else fits)
SCALE_FEWEST = 3                 # a panel too short for three such labels gets two or one, never a crowd
SCALE_EDGE_PX = 12               # a level this close to a panel edge would print half outside it
ROUND_STEPS = (1.0, 2.0, 2.5, 5.0)                            # price levels a trader reads at a glance
SCALE_STEPS = (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0)   # finer, only if no round step is SCALE_GAP_PX apart
TAG_CLEAR_PT = 24                # a scale label nearer the last-price tag than this is hidden under it
TAG_HALF_PX = 18                 # half the last-price tag's height: the price range leaves it this much room
TITLE_PAD_PT = 8                 # a panel title's baseline over its frame
LABEL_PT, LABELS = 13, 2         # an open position's text on the title row, and how many a row holds
PAGE_RIGHT = 0.965               # where the date and the title rows' position texts end

# dark palette (GitHub dark)
BG, PANEL, BORDER, TEXT, MUTED = "#0d1117", "#161b22", "#30363d", "#e6edf3", "#8b949e"
UP, DOWN = "#3fb950", "#f85149"
EMA_FAST_COLOR, EMA_SLOW_COLOR = "#58a6ff", "#d29922"
ENTRY_LINE, STOP_LINE = "#8b949e", "#f0883e"
# neighbours stay apart for color-blind eyes too (checked against PANEL)
BOOK_COLORS = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263")
DECIMALS = {"BTC": 0, "ETH": 2, "SOL": 2, "DOGE": 5, "kPEPE": 6, "WIF": 5, "FARTCOIN": 5, "TRUMP": 4,
            "HYPE": 3, "ZEC": 2, "XRP": 4, "NEAR": 4, "PUMP": 6, "ENA": 5, "ONDO": 5, "WLD": 5}
TF_NAMES = {60: "1m", 300: "5m", 600: "10m", 900: "15m", 1800: "30m", 3600: "1h", 14400: "4h", 86400: "1d"}


def desk_chart(bars: dict[str, list[Bar]], trades: Sequence[ClosedTrade], positions: Sequence[Position],
               profit: dict[str, list[tuple[float, float]]], now: float, tz: str, title: str, *,
               hours: float | None = None, profit_days: float = PROFIT_DAYS) -> bytes | None:
    """The hourly desk chart as PNG bytes, or None without matplotlib or with nothing to draw.

    One candle panel per key of `bars` (the caller passes report.chart_tf bars; the last `hours`
    are shown, report.chart_hours by default), with EMA20/EMA50, entries (^ long, v short) and
    exits (x: green net >= 0, red loss, grey unknown) of the trades given, and the given open
    positions' entry and stop. The bottom panel is what each account made over `profit_days`:
    name -> [(ts, dollars since those days began)]."""
    mpl = _matplotlib()
    if mpl is None:
        return None
    try:
        fig = _desk_figure(bars, trades, positions, profit, now, tz, title, hours=hours,
                           profit_days=profit_days, mpl=mpl)
        return None if fig is None else _png(fig, mpl)
    except Exception:
        log.warning("the desk chart could not be drawn; the report goes out without it", exc_info=True)
        return None


def equity_chart(series: dict[str, list[tuple[float, float]]], title: str, tz: str) -> bytes | None:
    """Book equity curves as PNG bytes (1280 x 800), or None without matplotlib or without data."""
    mpl = _matplotlib()
    if mpl is None:
        return None
    try:
        fig = _equity_figure(series, title, tz, mpl)
        return None if fig is None else _png(fig, mpl)
    except Exception:
        log.warning("the equity chart could not be drawn", exc_info=True)
        return None


def price_label(symbol: str, value) -> str:
    """A price with thousands separators: BTC in whole dollars, ETH and SOL in cents, others by
    size (four significant digits below 1). "n/a" when it is not a number."""
    x = _num(value)
    if x is None:
        return "n/a"
    from ctmc.perps.models import canonical_symbol
    canon = canonical_symbol(symbol)
    places = DECIMALS.get(canon) if canon else DECIMALS.get(str(symbol).upper())
    if places is None:
        size = abs(x)
        if size >= 1000:
            places = 0
        elif size >= 1 or size == 0:
            places = 2
        else:
            places = min(10, 3 - math.floor(math.log10(size)))
    return f"{x:,.{places}f}"


def marks(symbol: str, trades: Iterable[ClosedTrade], positions: Iterable[Position], start: float,
          end: float) -> dict[str, list]:
    """What one candle panel marks, worked out without matplotlib so it can be tested.

    entries: [(ts, price, side)] of trades and open positions opened inside [start, end], once
    per position even when partial closes repeat it; exits: [(ts, price, "win" | "loss" |
    "unknown")] closed inside the window (a net that is not a number is unknown, never a win);
    lines: [(side, entry, stop or None)] for every open position of the symbol."""
    entries: list[tuple[float, float, str]] = []
    exits: list[tuple[float, float, str]] = []
    lines: list[tuple[str, float, float | None]] = []
    seen: set[tuple] = set()

    def add_entry(side: str, ts: float | None, px: float | None) -> None:
        if ts is None or px is None or not start <= ts <= end or (side, ts, px) in seen:
            return
        seen.add((side, ts, px))
        entries.append((ts, px, side))

    for t in trades or ():
        side = getattr(t, "side", None)
        if str(getattr(t, "symbol", "")) != symbol or side not in ("long", "short"):
            continue
        add_entry(side, _num(getattr(t, "opened_at", None)), _price(getattr(t, "entry", None)))
        ts, px = _num(getattr(t, "closed_at", None)), _price(getattr(t, "exit", None))
        if ts is not None and px is not None and start <= ts <= end:
            net = _num(getattr(t, "net", None))
            exits.append((ts, px, "unknown" if net is None else "win" if net >= 0 else "loss"))
    for p in positions or ():
        side, px = getattr(p, "side", None), _price(getattr(p, "entry", None))
        if str(getattr(p, "symbol", "")) != symbol or side not in ("long", "short") or px is None:
            continue
        add_entry(side, _num(getattr(p, "opened_at", None)), px)
        lines.append((side, px, _price(getattr(p, "stop", None))))
    entries.sort(key=lambda e: e[0])
    exits.sort(key=lambda e: e[0])
    return {"entries": entries, "exits": exits, "lines": lines}


# --- figures ----------------------------------------------------------------------------------

def _desk_figure(bars, trades, positions, profit, now, tz, title, *, hours=None, profit_days=PROFIT_DAYS,
                 mpl: SimpleNamespace | None = None):
    """The desk chart as an unrendered Figure, or None when there is nothing to draw. Split from
    desk_chart so the tests can look at what is drawn."""
    mpl = mpl or _matplotlib()
    end = _num(now)
    if mpl is None or end is None:
        return None
    span_h = _num(hours)
    if span_h is None or span_h <= 0:
        span_h = float(PERPS_DEFAULTS["report"]["chart_hours"])
    days = _num(profit_days)
    if days is None or days <= 0:
        days = PROFIT_DAYS
    start = end - span_h * 3600.0
    trades, positions = list(trades or ()), list(positions or ())
    items = list((bars or {}).items())
    if len(items) > MAX_PANELS:
        log.warning("the desk chart shows the first %d of %d symbols", MAX_PANELS, len(items))
        items = items[:MAX_PANELS]
    panels = [_panel(str(symbol), series, trades, positions, start, end) for symbol, series in items]
    curves = _curves(profit, end - days * DAY_S, end)
    if not curves and not any(p.rows for p in panels):
        return None

    zone, abbrev = _zone(tz, end)
    x_of = _x_of(mpl)
    fig = mpl.Figure(figsize=(WIDTH_IN, HEIGHT_IN), dpi=DPI, facecolor=BG)
    n = len(panels)
    names_px = math.ceil(len(curves) / NAMES_A_ROW) * NAME_ROW_PT * DPI / 72
    gaps = [TITLE_GAP_PX] * (n - 1) + [PANEL_GAP_PX + names_px] * bool(n)      # in pixels, for any number of panels
    unit = ((TOP - BOTTOM) * HEIGHT_IN * DPI - sum(gaps)) / (3 * n + 2)
    rows = [px for gap in gaps for px in (3 * unit, gap)] + [2 * unit]         # panel, gap, panel, gap, ..., profit
    grid = fig.add_gridspec(len(rows), 1, height_ratios=rows, left=LEFT, right=RIGHT, top=TOP, bottom=BOTTOM,
                            hspace=0)
    first = last = None
    for i, p in enumerate(panels):
        ax = fig.add_subplot(grid[2 * i, 0], sharex=first)
        first, last = first or ax, ax
        _style(ax)
        ax.set_gid(f"panel:{p.symbol[:16]}")
        _draw_panel(ax, p, mpl, x_of, span_h)
        if i < n - 1:
            ax.tick_params(labelbottom=False)
    if first is not None:
        first.set_xlim(x_of(start), x_of(end))
        if span_h <= 72:            # ticks on whole local hours; past one day the label names the day
            step = next((s for s in (1, 2, 3, 4, 6, 12) if span_h / s <= 9), 24)
            first.xaxis.set_major_locator(mpl.dates.HourLocator(byhour=range(0, 24, step), tz=zone))
            first.xaxis.set_major_formatter(mpl.dates.DateFormatter("%H:%M" if span_h <= 24 else "%a %H:%M", tz=zone))
        else:
            first.xaxis.set_major_locator(mpl.dates.DayLocator(tz=zone))
            first.xaxis.set_major_formatter(_day_formatter(mpl, zone))
        last.set_xlabel(f"time ({abbrev})", color=MUTED, fontsize=14)
        fig.legend(handles=_key(mpl), loc="upper center", bbox_to_anchor=(0.46, 0.962), ncol=4, fontsize=14,
                   frameon=False, labelcolor=TEXT, handlelength=2.2, columnspacing=1.8, borderaxespad=0,
                   borderpad=0.3, labelspacing=0.45)

    ax = fig.add_subplot(grid[2 * n, 0])
    _style(ax)
    ax.set_gid("panel:profit")
    _draw_profit(ax, curves, mpl, x_of, f"Paper profit by book · last {days:g} days")
    ax.set_xlim(x_of(end - days * DAY_S), x_of(end))
    ax.xaxis.set_major_locator(mpl.dates.DayLocator(tz=zone))
    ax.xaxis.set_major_formatter(_day_formatter(mpl, zone))

    fig.text(LEFT, 0.99, _plain(title, 60), ha="left", va="top", fontsize=24, fontweight="bold", color=TEXT)
    fig.text(PAGE_RIGHT, 0.988, f"{_day(datetime.fromtimestamp(end, zone))} "
             f"{datetime.fromtimestamp(end, zone):%H:%M} {abbrev}", ha="right", va="top", fontsize=16, color=MUTED)
    return fig


def _day(dt: datetime) -> str:
    """Fri Dec 18: the report's one date style (US order, weekday, no zero-padded day)."""
    return f"{dt:%a %b} {dt.day}"


def _day_formatter(mpl: SimpleNamespace, zone):
    """Day ticks labelled in the report's date style, in the owner's timezone (a bad tick: no label)."""
    def label(v, _pos=None) -> str:
        try:
            return _day(mpl.dates.num2date(v, tz=zone))
        except (ValueError, OverflowError, TypeError):
            return ""
    return mpl.FuncFormatter(label)


def _equity_figure(series, title, tz, mpl: SimpleNamespace):
    curves = _curves(series)
    if not curves:
        return None
    stamps = [ts for pts in curves.values() for ts, _ in pts]
    first_ts, last_ts = min(stamps), max(stamps)
    zone, abbrev = _zone(tz, last_ts)
    x_of = _x_of(mpl)
    fig = mpl.Figure(figsize=EQUITY_SIZE_IN, dpi=DPI, facecolor=BG)
    ax = fig.add_subplot(1, 1, 1)
    fig.subplots_adjust(left=LEFT, right=RIGHT, top=0.86, bottom=0.12)
    _style(ax)
    ax.set_gid("panel:equity")
    _draw_equity(ax, curves, mpl, x_of)
    pad = (last_ts - first_ts) * 0.02 or 3600.0
    ax.set_xlim(x_of(first_ts - pad), x_of(last_ts + pad))
    locator = mpl.dates.AutoDateLocator(tz=zone)
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(mpl.dates.ConciseDateFormatter(locator, tz=zone))
    ax.xaxis.get_offset_text().set_color(MUTED)
    ax.xaxis.get_offset_text().set_fontsize(13)
    ax.set_xlabel(f"time ({abbrev})", color=MUTED, fontsize=14)
    fig.text(LEFT, 0.965, _plain(title, 60), ha="left", va="top", fontsize=24, fontweight="bold", color=TEXT)
    return fig


def _draw_panel(ax, p: SimpleNamespace, mpl: SimpleNamespace, x_of: Callable[[float], float], span_h: float) -> None:
    if not p.rows:
        ax.set_title(f"{p.label} · n/a", loc="left", color=TEXT, fontsize=17, fontweight="bold", pad=TITLE_PAD_PT)
        ax.text(0.5, 0.5, f"{p.label}: no bars in the last {span_h:g} h (n/a)", transform=ax.transAxes,
                ha="center", va="center", color=MUTED, fontsize=16)
        ax.set_yticks([])
        return
    rows, m, sym = p.rows, p.marks, p.symbol
    ys = [r[3] for r in rows] + [r[2] for r in rows]
    ys += [v for _, v in p.ema["ema20"] + p.ema["ema50"]]
    ys += [px for _, px, _ in m["entries"] + m["exits"]]
    ys += [v for _, entry, stop in m["lines"] for v in (entry, stop) if v is not None]
    lo, hi = min(ys), max(ys)
    pad = (hi - lo) * 0.06 or hi * 0.002
    ax.set_ylim(*_tag_room(ax, lo - pad, hi + pad, rows[-1][4]))

    half = p.step * 0.36 / DAY_S
    min_body = (hi - lo) * 0.004 or hi * 1e-5           # a doji still shows as a thin bar
    bodies, wicks, colors = [], [], []
    for t, o, h, l, c, _closed in rows:
        x = x_of(t + p.step / 2)
        y0, y1 = min(o, c), max(o, c)
        if y1 - y0 < min_body:
            mid = (y0 + y1) / 2
            y0, y1 = mid - min_body / 2, mid + min_body / 2
        bodies.append([(x - half, y0), (x - half, y1), (x + half, y1), (x + half, y0)])
        wicks.append([(x, l), (x, h)])
        colors.append(UP if c >= o else DOWN)
    wick_lines = mpl.LineCollection(wicks, colors=colors, linewidths=1.4, zorder=2)
    wick_lines.set_gid("wicks")
    ax.add_collection(wick_lines, autolim=False)
    body_shapes = mpl.PolyCollection(bodies, facecolors=colors, edgecolors=colors, linewidths=0.6, zorder=3)
    body_shapes.set_gid("candles")
    ax.add_collection(body_shapes, autolim=False)

    for name, color in (("ema20", EMA_FAST_COLOR), ("ema50", EMA_SLOW_COLOR)):
        pts = p.ema[name]
        if pts:
            (line,) = ax.plot([x_of(t + p.step / 2) for t, _ in pts], [v for _, v in pts], color=color, lw=2.2, zorder=4)
            line.set_gid(name)

    for side, shape, color in (("long", "^", UP), ("short", "v", DOWN)):
        pts = [(ts, px) for ts, px, s in m["entries"] if s == side]
        if pts:
            dots = ax.scatter([x_of(ts) for ts, _ in pts], [px for _, px in pts], marker=shape, s=200,
                              facecolors=color, edgecolors=TEXT, linewidths=1.2, zorder=6)
            dots.set_gid(f"entries:{side}")
    for outcome, color in (("win", UP), ("loss", DOWN), ("unknown", MUTED)):
        pts = [(ts, px) for ts, px, o in m["exits"] if o == outcome]
        if pts:
            dots = ax.scatter([x_of(ts) for ts, _ in pts], [px for _, px in pts], marker="x", s=180, color=color,
                              linewidths=3.2, zorder=7)
            dots.set_gid(f"exits:{outcome}")

    for side, entry, stop in m["lines"]:
        line = ax.axhline(entry, color=ENTRY_LINE, ls="--", lw=1.8, zorder=4.5)
        line.set_gid("position:entry")
        if stop is not None:
            line = ax.axhline(stop, color=STOP_LINE, ls="--", lw=1.8, zorder=4.5)
            line.set_gid("position:stop")
    first_open, last_close = rows[0][1], rows[-1][4]
    shown_h = (rows[-1][0] + p.step - rows[0][0]) / 3600.0
    window = f"{shown_h / 24:.2g}d" if shown_h >= 47.5 else f"{shown_h:.3g}h"
    ax.set_title(f"{p.label} {p.tf} · {price_label(sym, last_close)} · {(last_close / first_open - 1) * 100:+.2f}% "
                 f"{window}", loc="left", color=TEXT, fontsize=17, fontweight="bold", pad=TITLE_PAD_PT)
    _name_positions(ax, _position_texts(sym, m["lines"]))
    last = ax.annotate(price_label(sym, last_close), xy=(1.0, last_close), xycoords=("axes fraction", "data"),
                       xytext=(6, 0), textcoords="offset points", ha="left", va="center", fontsize=14,
                       fontweight="bold", color=BG, annotation_clip=False, zorder=9,
                       bbox={"boxstyle": "round,pad=0.3", "fc": UP if rows[-1][4] >= rows[-1][1] else DOWN, "ec": "none"})
    last.set_gid("last-price")
    _price_scale(ax, mpl, lambda v: price_label(sym, v), avoid=last_close)


def _draw_profit(ax, curves: dict[str, list[tuple[float, float]]], mpl: SimpleNamespace,
                 x_of: Callable[[float], float], heading: str) -> None:
    """One line per account, all from $0, over a line at zero. The names, each with its latest amount, stand in rows
    between the heading and the frame, so that they never cover a line."""
    rows = math.ceil(len(curves) / NAMES_A_ROW)
    ax.set_title(heading, loc="left", color=TEXT, fontsize=17, fontweight="bold",
                 pad=TITLE_PAD_PT + rows * NAME_ROW_PT)
    if not curves:
        ax.text(0.5, 0.5, "no results in this window yet (n/a)", transform=ax.transAxes,
                ha="center", va="center", color=MUTED, fontsize=16)
        ax.set_yticks([])
        return
    ax.axhline(0, color=MUTED, lw=1.4, zorder=2).set_gid("zero")
    handles, labels = [], []
    for i, (name, pts) in enumerate(curves.items()):
        (line,) = ax.plot([x_of(ts) for ts, _ in pts], [made for _, made in pts],
                          color=BOOK_COLORS[i % len(BOOK_COLORS)], lw=2.4, marker="o" if len(pts) == 1 else None, ms=7,
                          zorder=3)
        line.set_gid(f"profit:{name}")
        handles.append(line)
        labels.append(f"{_plain(name, 20)}  {_dollars(pts[-1][1])}")
    ax.legend(handles, labels, loc="lower left", bbox_to_anchor=(0, 1), ncol=NAMES_A_ROW, fontsize=14, frameon=False,
              labelcolor=TEXT, handlelength=1.4, handletextpad=0.5, columnspacing=1.5, borderpad=0, borderaxespad=0.3,
              labelspacing=NAME_ROW_PT / 14 - 1.2)
    values = [0.0, *(made for pts in curves.values() for _, made in pts)]
    lo, hi = min(values), max(values)
    pad = (hi - lo) * 0.2 or 1.0                 # enough to label $0 when every account is on the same side of it
    ax.set_ylim(lo - pad, hi + pad)
    _price_scale(ax, mpl, _dollars)


def _dollars(value: float) -> str:
    """+$1,012, -$38, $0: whole dollars made, for matplotlib (which reads a bare $ as math)."""
    whole = round(value)
    return f"{'+' if whole > 0 else '-' if whole < 0 else ''}\\${abs(whole):,}"


def _draw_equity(ax, curves: dict[str, list[tuple[float, float]]], mpl: SimpleNamespace,
                 x_of: Callable[[float], float]) -> None:
    values = [eq for pts in curves.values() for _, eq in pts]
    lo, hi = min(values), max(values)
    handles, labels = [], []
    for i, (book, pts) in enumerate(sorted(curves.items(), key=lambda kv: kv[0] != "base")):   # base first
        (line,) = ax.plot([x_of(ts) for ts, _ in pts], [eq for _, eq in pts], color=BOOK_COLORS[i % len(BOOK_COLORS)],
                          lw=2.4, marker="o" if len(pts) == 1 else None, ms=7, zorder=3)
        line.set_gid(f"equity:{book}")
        handles.append(line)
        labels.append(f"{_plain(book, 20)}  {pts[-1][1]:,.2f}")
    ax.legend(handles, labels, loc="upper left", fontsize=14, ncol=min(3, len(handles)), facecolor=PANEL,
              edgecolor=BORDER, labelcolor=TEXT, framealpha=0.9)
    pad = (hi - lo) * 0.12 or max(abs(hi) * 0.002, 1.0)
    ax.set_ylim(lo - pad, hi + pad * 3)                  # head room for the legend
    places = 0 if hi - lo >= 20 else 2
    _price_scale(ax, mpl, lambda v: f"{v:,.{places}f}")


def _key(mpl: SimpleNamespace) -> list:
    """Legend entries for the candle panels: shapes and line styles, never text glyphs."""
    line = mpl.Line2D
    return [line([], [], color=EMA_FAST_COLOR, lw=2.6, label="EMA20"),
            line([], [], color=EMA_SLOW_COLOR, lw=2.6, label="EMA50"),
            line([], [], ls="none", marker="^", ms=13, mfc=UP, mec=TEXT, label="long entry"),
            line([], [], ls="none", marker="v", ms=13, mfc=DOWN, mec=TEXT, label="short entry"),
            line([], [], ls="none", marker="x", ms=12, mew=3, color=UP, label="exit, win"),
            line([], [], ls="none", marker="x", ms=12, mew=3, color=DOWN, label="exit, loss"),
            line([], [], color=ENTRY_LINE, ls="--", lw=2, label="open entry"),
            line([], [], color=STOP_LINE, ls="--", lw=2, label="stop")]


def _height_px(ax) -> float:
    return ax.get_position().height * ax.figure.get_figheight() * ax.figure.dpi


def _price_scale(ax, mpl: SimpleNamespace, fmt: Callable[[float], str], avoid: float | None = None) -> None:
    """A price scale that reads on a phone: a few levels (see _scale_ticks) and, when `avoid` is the last
    close, its tag's neighbour left blank, since the tag covers it and shows the price better anyway."""
    lo, hi = ax.get_ylim()
    clear_px = TAG_CLEAR_PT * ax.figure.dpi / 72.0
    ticks = _scale_ticks(lo, hi, _height_px(ax), avoid, clear_px)
    if ticks:
        ax.set_yticks(ticks)
    else:                                        # a range too odd for the rule: matplotlib's own few steps
        ax.yaxis.set_major_locator(mpl.MaxNLocator(nbins=3))

    def label(v, _pos=None) -> str:
        if avoid is not None:
            try:                                 # measured at draw time, in the pixels the tag covers
                (_, y), (_, y_last) = ax.transData.transform([(0.0, v), (0.0, avoid)])
                if abs(y - y_last) < clear_px:
                    return ""
            except Exception:
                pass
        return fmt(v)
    ax.yaxis.set_major_formatter(mpl.FuncFormatter(label))


def _scale_ticks(lo: float, hi: float, height_px: float, avoid: float | None = None,
                 clear_px: float = 0.0) -> list[float]:
    """Price-scale levels for a panel `height_px` tall: three to five labels clear of the panel's edges and at
    least SCALE_MIN_PX apart, or two or one where a short panel has no room for three. Preferred in this
    order: SCALE_GAP_PX apart, a round step (1, 2, 2.5 or 5 x 10^k) over a finer one (1.5, 3, 4, 6, 8), then
    the wider gap while still tight, else at most SCALE_LABELS labels and then as many as fit. A level within
    clear_px of `avoid` is not counted, because its label is hidden under the last-price tag. [] when
    nothing fits."""
    span = hi - lo
    if not (math.isfinite(span) and span > 0 and height_px > 0):
        return []
    px = height_px / span
    unit = 10.0 ** math.floor(math.log10(span / 5))
    best: list[float] = []
    best_key: tuple | None = None
    for scale in (unit / 10, unit, unit * 10):
        for m in SCALE_STEPS:
            step = m * scale
            ticks = [i * step for i in range(math.ceil(lo / step), math.floor(hi / step) + 1)
                     if SCALE_EDGE_PX <= (i * step - lo) * px <= height_px - SCALE_EDGE_PX]
            shown = [t for t in ticks if avoid is None or abs(t - avoid) * px >= clear_px]
            gap = step * px
            if gap < SCALE_MIN_PX or not 1 <= len(shown) <= 5:
                continue
            tight = gap < SCALE_GAP_PX
            key = (max(0, SCALE_FEWEST - len(shown)), tight, m not in ROUND_STEPS, -gap if tight else 0.0,
                   len(shown) > SCALE_LABELS, -len(shown), step)
            if best_key is None or key < best_key:
                best, best_key = ticks, key
    return best


def _position_texts(sym: str, lines: list) -> list[tuple[str, str]]:
    """(text, color) from left to right for a title row: "short 3,300.00 · " and "stop 3,341.00", each in its
    line's color; a second book's position in the coin after the first, and "+1" for a third."""
    out: list[tuple[str, str]] = []
    for side, entry, stop in lines[:LABELS]:
        lead = "   " if out else ""
        if stop is None:
            out.append((f"{lead}{side} {price_label(sym, entry)}", ENTRY_LINE))
        else:
            out += [(f"{lead}{side} {price_label(sym, entry)} · ", ENTRY_LINE),
                    (f"stop {price_label(sym, stop)}", STOP_LINE)]
    if len(lines) > LABELS:
        out.append((f"   +{len(lines) - LABELS}", MUTED))
    return out


def _name_positions(ax, texts: list[tuple[str, str]]) -> None:
    """The open positions on the panel's title row, right-aligned with the date at the top of the page: no text
    stands on a candle. Written from the right end, each piece against the one after it."""
    after = None
    for text, color in reversed(texts):
        if after is None:
            place = {"xy": (PAGE_RIGHT, 1.0), "xycoords": ("figure fraction", "axes fraction"),
                     "xytext": (0, TITLE_PAD_PT), "textcoords": "offset points", "va": "baseline"}
        else:
            place = {"xy": (0.0, 0.0), "xycoords": after, "va": "bottom"}
        after = ax.annotate(text, ha="right", fontsize=LABEL_PT, color=color, annotation_clip=False, zorder=8, **place)
        after.set_gid("position:text")


def _tag_room(ax, lo: float, hi: float, last: float) -> tuple[float, float]:
    """The y range widened just enough that the last-price tag, centred on its price, stays beside its own
    panel: a close at the window's high would push it into the title row."""
    height_px = _height_px(ax)
    if height_px <= 3 * TAG_HALF_PX:
        return lo, hi
    share = TAG_HALF_PX / height_px              # of the panel's height, left above and under the last close
    hi = max(hi, (last - share * lo) / (1 - share))
    lo = min(lo, (last - share * hi) / (1 - share))
    return lo, hi


def _style(ax) -> None:
    ax.set_facecolor(PANEL)
    for spine in ax.spines.values():
        spine.set_color(BORDER)
    ax.tick_params(colors=MUTED, labelsize=14, length=4)
    ax.grid(True, color=BORDER, alpha=0.6, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.yaxis.tick_right()
    ax.yaxis.set_label_position("right")


def _png(fig, mpl: SimpleNamespace) -> bytes:
    """Render to PNG and free the figure's artists; nothing global is touched."""
    buf = io.BytesIO()
    try:
        mpl.FigureCanvasAgg(fig).print_png(buf)
        return buf.getvalue()
    finally:
        fig.clear()
        buf.close()


# --- data preparation -------------------------------------------------------------------------

def _panel(symbol: str, series, trades: list, positions: list, start: float, end: float) -> SimpleNamespace:
    """Everything one candle panel needs: bars inside the window, EMAs settled on a bounded tail
    of closed bars before it, and the marks."""
    rows = _clean_bars(series, end)
    diffs = sorted(b[0] - a[0] for a, b in zip(rows[-60:], rows[-59:]) if b[0] > a[0])
    step = min(max(diffs[len(diffs) // 2] if diffs else 900, 60), 86400)    # a stray timestamp cannot widen it
    rows = [r for r in rows if r[0] >= start - EMA_WARMUP_BARS * step]
    closed = [r for r in rows if r[5]]
    ema = {}
    for name, period in (("ema20", EMA_FAST), ("ema50", EMA_SLOW)):
        values = _ema([r[4] for r in closed], period)
        ema[name] = [(r[0], v) for r, v in zip(closed, values) if v is not None and r[0] >= start]
    return SimpleNamespace(symbol=symbol, label=_plain(symbol, 12) or "?", step=step,
                           tf=TF_NAMES.get(step, f"{step // 60}m" if step % 60 == 0 else f"{step}s"),
                           rows=[r for r in rows if r[0] >= start], ema=ema,
                           marks=marks(symbol, trades, positions, start, end))


def _clean_bars(series, end: float) -> list[tuple[int, float, float, float, float, bool]]:
    """(t, o, h, l, c, closed) of the usable bars up to `end`, oldest first, one per open time.
    A bar with a missing, non-finite or non-positive price is left out; h and l are widened to
    cover o and c, so a slightly inconsistent bar still draws."""
    rows = []
    for bar in series or ():
        t = _num(getattr(bar, "t", None))
        prices = [_price(getattr(bar, k, None)) for k in ("o", "h", "l", "c")]
        if t is None or t > end or None in prices:
            continue
        o, h, l, c = prices
        rows.append((int(t), o, max(o, h, l, c), min(o, h, l, c), c, getattr(bar, "closed", True) is not False))
    rows.sort(key=lambda r: r[0])
    out: list = []
    for row in rows:
        if out and out[-1][0] == row[0]:
            out[-1] = row
        else:
            out.append(row)
    return out


def _ema(values: list[float], period: int) -> list[float | None]:
    """EMA seeded with the simple average of the first `period` values, alpha 2/(period+1), as in
    indicators.ema; None until there are enough values."""
    out: list[float | None] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    k = 2.0 / (period + 1)
    e = sum(values[:period]) / period
    out[period - 1] = e
    for i in range(period, len(values)):
        e += k * (values[i] - e)
        out[i] = e
    return out


def _curves(series, start: float | None = None, end: float | None = None) -> dict[str, list[tuple[float, float]]]:
    """book -> [(ts, equity)], finite, inside [start, end], sorted, thinned for drawing."""
    out = {}
    for book, points in (series or {}).items():
        clean = []
        for point in points or ():
            try:
                ts, value = _num(point[0]), _num(point[1])
            except (TypeError, IndexError, KeyError):
                continue
            if ts is None or value is None or (start is not None and ts < start) or (end is not None and ts > end):
                continue
            clean.append((ts, value))
        if clean:
            clean.sort(key=lambda pt: pt[0])
            out[str(book)] = _thin(clean, MAX_LINE_POINTS)
    return out


def _thin(points: list[tuple[float, float]], limit: int) -> list[tuple[float, float]]:
    """At most about `limit` points that keep the curve's shape: each bucket's lowest and highest
    point in time order (so drawdowns stay visible), plus the first and the latest point."""
    if len(points) <= limit:
        return points
    size = math.ceil(len(points) / max(1, limit // 2))
    out = [points[0]]
    for i in range(0, len(points), size):
        bucket = points[i:i + size]
        low, high = min(bucket, key=lambda pt: pt[1]), max(bucket, key=lambda pt: pt[1])
        for pt in sorted({low, high}, key=lambda pt: pt[0]):
            if pt[0] > out[-1][0]:
                out.append(pt)
    if out[-1] != points[-1]:
        out.append(points[-1])
    return out


# --- small helpers ----------------------------------------------------------------------------

def _matplotlib() -> SimpleNamespace | None:
    """The matplotlib pieces used here, or None when it is not installed (the chart is optional)."""
    try:
        from matplotlib import dates
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.collections import LineCollection, PolyCollection
        from matplotlib.figure import Figure
        from matplotlib.lines import Line2D
        from matplotlib.ticker import FuncFormatter, MaxNLocator
    except Exception:                    # not installed, or broken: the report goes out as text
        return None
    return SimpleNamespace(dates=dates, FigureCanvasAgg=FigureCanvasAgg, LineCollection=LineCollection,
                           PolyCollection=PolyCollection, Figure=Figure, Line2D=Line2D,
                           FuncFormatter=FuncFormatter, MaxNLocator=MaxNLocator)


def _x_of(mpl: SimpleNamespace) -> Callable[[float], float]:
    """Epoch seconds -> matplotlib date number (days), whatever date epoch matplotlib uses."""
    epoch = mpl.dates.date2num(datetime(1970, 1, 1, tzinfo=timezone.utc))
    return lambda ts: epoch + ts / DAY_S


def _zone(tz, at: float) -> tuple[Any, str]:
    """(tzinfo, abbreviation at `at`) for an IANA name. An unknown name falls back to UTC, so a
    typo costs a label, not the chart."""
    try:
        zone: Any = ZoneInfo(str(tz))
    except Exception:                    # ZoneInfoNotFoundError, ValueError for odd keys, OSError
        log.warning("unknown timezone %r for the chart; using UTC", tz)
        zone = timezone.utc
    try:
        abbrev = datetime.fromtimestamp(at, zone).strftime("%Z") or "UTC"
    except (OverflowError, OSError, ValueError):
        abbrev = "UTC"
    return zone, _plain(abbrev, 12)


def _num(value) -> float | None:
    """A finite float, or None (a bool is not a number here)."""
    if isinstance(value, bool):
        return None
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _price(value) -> float | None:
    x = _num(value)
    return x if x is not None and x > 0 else None


def _plain(text, limit: int) -> str:
    """Text safe to draw: control characters and emoji dropped (the font has no emoji), length
    limited, and "$" escaped so matplotlib never reads a title like "+$18 / -$9" as math."""
    s = "".join(ch if ch.isprintable() and ord(ch) <= 0xFFFF else " " for ch in str(text))
    s = " ".join(s.split())
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s.replace("$", r"\$")
