#!/usr/bin/env python3
"""Long holds: do trend entries held for days to months, with the stop trailing far behind, make money?

The desk's intraday setups lost money before costs (setups/README.md), and the owner asked for a book that
can hold for days to months. This study measures that idea on years of public history, for every coin the
desk trades, before the desk gets such a book.

Rules under test, per coin, on hourly Binance USD-M bars (UTC):
  entry   a daily (or 4-hour) bar closes beyond the highest high / lowest low of the N bars before it;
          filled at that close, market order
  stop    K x ATR(20) of that timeframe away from the close
  trail   M x ATR(20) behind the best price since the fill; the stop only ever tightens (a chandelier, the
          same rule as ctmc/perps/exits.py, read once an hour)
  exit    the stop, and nothing else: no profit target, no time limit
One position per coin: a new signal while a position is open is ignored, as the desk's books do.

Costs: taker fee and slippage on both sides, and the funding actually charged while the position was open.
Results are in R, the planned loss of one trade (RISK_USD); every trade risks the same amount.

vectorbt runs the grid (research only: it is not installed in the bot's image, see
research/requirements-research.txt). --check replays columns through the plain-Python loop in this file
and fails unless both give the same trades: two independent simulators, one answer.

    python research/long_hold.py --data ~/ctmc-history --cache ~/ctmc-history/hourly.npz --out out/long_hold --check

--book skips the grid and reports the one rule a long-hold book of the desk trades (BOOK_RULES: the `swing`
and `swing1h` books in ctmc/perps/config.py) in one account with that book's limits (BOOK): every coin at
once, 8 trades at most, $100 of margin a trade. Those are the figures quoted in setups/README.md.

    python research/long_hold.py --data ~/ctmc-history --cache ~/ctmc-history/hourly.npz --out out/long_hold --book
    python research/long_hold.py --data ~/ctmc-history --cache ~/ctmc-history/hourly.npz --out out/long_hold --book swing1h

This is a study of the rules on hourly bars, not a replay of the bot: the bot reads the trail every minute,
ranks coins that signal together by score and trades Hyperliquid prices.
"""
from __future__ import annotations

import argparse
import asyncio
import functools
import itertools
import json
import random
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ctmc.perps import history  # noqa: E402
from ctmc.perps.config import PERPS_DEFAULTS  # noqa: E402
from ctmc.perps.models import SYMBOLS  # noqa: E402

FEE = 0.0005            # taker, each side (PERPS_DEFAULTS costs.taker_fee)
SLIP = 0.0005           # each side; the desk charges 2 bps on entries and 5 bps on stops
RISK_USD = 15.0         # planned loss of one trade = 1R (PERPS_DEFAULTS risk.max_loss_usd)
ATR_N = 20
EMA_N = 100             # trend filters: the close against this many bars' average
TF_HOURS = {"1d": 24, "4h": 4, "1h": 1}
SPLIT = pd.Timestamp("2024-01-01", tz="UTC")      # choose rules before it, confirm after it
# Binance reused a ticker: PUMPUSDT was another token until June 2025 and has been pump.fun's since 10 July 2025.
LISTED = {"PUMP": pd.Timestamp("2025-07-10 12:00", tz="UTC")}
GRID = {
    "1d": {"n": [10, 20, 55], "filt": ["none", "trend", "btc"], "k": [2.0, 3.0], "m": [3.0, 4.0, 6.0, 8.0]},
    "4h": {"n": [30, 60, 120], "filt": ["none", "trend", "btc"], "k": [3.0, 5.0], "m": [6.0, 10.0, 15.0, 20.0]},
}
# The limits of one book of the desk, for portfolio(): $100 of margin a trade, the highest leverage whose
# planned loss fits, a fixed number of trades at once on a $1,000 account that is topped up when it runs low.
BOOK = {"margin": 100.0, "ladder": (10, 8, 6, 5, 4, 3, 2.5, 2, 1.5, 1.2, 1), "max_loss": 20.0, "max_open": 8,
        "max_same": 8, "equity": 1000.0, "refill_below": 850.0, "refill": 1000.0, "liq_buffer": 2.0}
# The rule each long-hold book trades (tests/test_long_hold_study.py holds them to the books' settings).
# swing: a 4h close beyond the 30 bars before it, any trend, the stop 3 ATR(14) away and the trail 10 ATR(14)
# behind the best price, never closer than the first stop's distance. swing1h: the same on 1h bars, over the
# same five days (120 bars).
BOOK_RULES = {
    "swing": {"tf": "4h", "n": 30, "filt": "none", "k": 3.0, "m": 10.0, "atr_n": 14, "floor_r": 1.0},
    "swing1h": {"tf": "1h", "n": 120, "filt": "none", "k": 3.0, "m": 10.0, "atr_n": 14, "floor_r": 1.0},
}


# ---------------------------------------------------------------- data

async def _download(dest: Path, symbols: list[str], start: date, end: date) -> None:
    import httpx
    files = []
    for sym in symbols:
        files += history.kline_files(sym, "1h", start, end) + history.funding_files(sym, start, end)
    for attempt in range(8):
        async with httpx.AsyncClient(timeout=60) as http:
            res = await history.download(files, dest, http)
        if not res.failed:
            return
        await asyncio.sleep(3 + attempt)
    raise SystemExit(f"{len(res.failed)} files failed to download, e.g. {res.failed[:3]}")


def load(data: Path, cache: Path | None, symbols: list[str], start: date, end: date, fetch: bool) -> dict:
    """{symbol: (hourly bars o h l c v on a gap-free UTC grid, funding rate per hour on the same grid)}."""
    if cache and cache.exists():                        # plain arrays, written below by this script
        with np.load(cache, allow_pickle=False) as z:
            syms = [k[:-2] for k in z.files if k.endswith(":t")]
            return {sym: (pd.DataFrame(z[f"{sym}:b"], columns=list("ohlcv"),
                                       index=pd.to_datetime(z[f"{sym}:t"], unit="s", utc=True)),
                          pd.Series(z[f"{sym}:f"], index=pd.to_datetime(z[f"{sym}:t"], unit="s", utc=True)))
                    for sym in syms}
    if fetch:
        asyncio.run(_download(data, symbols, start, end))
    out = {}
    for sym in symbols:
        pair = history.pair(sym)
        files = sorted(data.glob(f"monthly/klines/{pair}/1h/*.zip")) + sorted(data.glob(f"daily/klines/{pair}/1h/*.zip"))
        bars = history.read_klines(files)
        if not bars:
            continue
        df = pd.DataFrame({"o": [b.o for b in bars], "h": [b.h for b in bars], "l": [b.l for b in bars],
                           "c": [b.c for b in bars], "v": [b.v for b in bars]},
                          index=pd.to_datetime([b.t for b in bars], unit="s", utc=True))
        df = df[~df.index.duplicated()].sort_index()
        if sym in LISTED:
            df = df[df.index >= LISTED[sym]]
        grid = pd.date_range(df.index[0], df.index[-1], freq="1h")
        df = df.reindex(grid)
        df["c"] = df["c"].ffill()                       # a missing hour is a flat bar at the last close
        for col in ("o", "h", "l"):
            df[col] = df[col].fillna(df["c"])
        df["v"] = df["v"].fillna(0.0)
        rows = history.read_funding(sorted(data.glob(f"monthly/fundingRate/{pair}/*.zip")))
        fund = pd.Series(0.0, index=grid)
        if rows:
            f = pd.DataFrame(list(rows), columns=["t", "rate", "interval_h"])
            f["t"] = pd.to_datetime(f["t"], unit="s", utc=True).dt.floor("1h")
            f = f.drop_duplicates("t").set_index("t")
            fund = f["rate"].reindex(grid).fillna(0.0)
            last = f.index[-1]
            if last < grid[-1]:                         # funding files end before the bars: carry the recent average
                tail = f.iloc[-90:]
                per_h = float(tail["rate"].sum() / max(1.0, tail["interval_h"].sum()))
                fund[fund.index > last] = per_h
        out[sym] = (df, fund)
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        arrays = {}
        for sym, (df, fund) in out.items():
            arrays[f"{sym}:t"] = (df.index.asi8 // 10 ** 9) if df.index.unit == "ns" else df.index.as_unit("s").asi8
            arrays[f"{sym}:b"] = df[list("ohlcv")].to_numpy()
            arrays[f"{sym}:f"] = fund.to_numpy()
        with open(cache, "wb") as fh:
            np.savez_compressed(fh, **arrays)
    return out


# ---------------------------------------------------------------- signals

def tf_bars(h: pd.DataFrame, tf: str) -> pd.DataFrame:
    """Complete bars of `tf` built from the hourly bars, labelled by their opening time."""
    rule = {"1d": "1D", "4h": "4h", "1h": "1h"}[tf]
    g = h.resample(rule, label="left", closed="left")
    b = pd.DataFrame({"o": g["o"].first(), "h": g["h"].max(), "l": g["l"].min(), "c": g["c"].last(),
                      "n": g["c"].count()})
    return b[b["n"] == TF_HOURS[tf]].drop(columns="n")


def wilder_atr(b: pd.DataFrame, n: int = ATR_N) -> pd.Series:
    pc = b["c"].shift(1)
    tr = pd.concat([b["h"] - b["l"], (b["h"] - pc).abs(), (b["l"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def signals(h: pd.DataFrame, tf: str, n: int, filt: str, btc: pd.DataFrame | None, atr_n: int = ATR_N) -> tuple:
    """(long, short, atr) on the hourly grid. A signal sits on the hourly bar whose close completes the
    `tf` bar, and `atr` holds the ATR of the last completed `tf` bar from that hour on: nothing is known early."""
    b = tf_bars(h, tf)
    atr = wilder_atr(b, atr_n)
    up = b["h"].rolling(n).max().shift(1)
    dn = b["l"].rolling(n).min().shift(1)
    long = (b["c"] > up) & atr.notna()
    short = (b["c"] < dn) & atr.notna()
    if filt != "none":
        src = b if filt == "trend" or btc is None else tf_bars(btc, tf)
        ema = src["c"].ewm(span=EMA_N, adjust=False, min_periods=EMA_N).mean()
        above = (src["c"] > ema).reindex(b.index)
        below = (src["c"] < ema).reindex(b.index)
        long &= above.fillna(False).astype(bool)
        short &= below.fillna(False).astype(bool)
    last_hour = b.index + pd.Timedelta(hours=TF_HOURS[tf] - 1)
    pos = h.index.get_indexer(last_hour)
    ok = pos >= 0
    L = np.zeros(len(h), dtype=bool)
    S = np.zeros(len(h), dtype=bool)
    A = np.full(len(h), np.nan)
    L[pos[ok]] = long.to_numpy()[ok]
    S[pos[ok]] = short.to_numpy()[ok]
    A[pos[ok]] = atr.to_numpy()[ok]
    return L, S, pd.Series(A).ffill().to_numpy()


# ---------------------------------------------------------------- the two simulators

@functools.cache
def _chandelier():
    """The trail as vectorbt's stop hook, compiled once: vectorbt keeps a stop as a fraction below the best
    price, so the level kept here is turned back into that fraction every hour."""
    from numba import njit

    @njit
    def chandelier_nb(c, atr, m, level, level_i):
        col = c.col
        if c.position_now == 0 or np.isnan(c.curr_stop):
            return c.curr_stop, c.curr_trail
        long = c.position_now > 0
        if level_i[col] != c.init_i:                    # first hour after a fill: the stop K x ATR from the close
            level_i[col] = c.init_i
            level[col] = c.init_price * (1.0 - c.curr_stop) if long else c.init_price * (1.0 + c.curr_stop)
        best = c.curr_price                             # best price since the fill, up to the hour before
        a = atr[c.i - 1]
        if long:
            cand = best - m[col] * a
            if cand > level[col]:
                level[col] = cand
            frac = 1.0 - level[col] / best
        else:
            cand = best + m[col] * a
            if cand < level[col]:
                level[col] = cand
            frac = level[col] / best - 1.0
        return max(frac, 0.0), True

    return chandelier_nb


def run_vbt(h: pd.DataFrame, L: np.ndarray, S: np.ndarray, stop: np.ndarray, atr: np.ndarray,
            m: np.ndarray, sides: str = "both") -> np.ndarray:
    """vectorbt: one column per rule set. Returns its trade records."""
    import vectorbt as vbt

    cols = L.shape[1]
    size = np.where(stop > 0, RISK_USD / stop, np.nan)
    kw = dict(entries=L, exits=False, short_entries=S, short_exits=False)
    if sides == "long":
        kw = dict(entries=L, exits=False)
    elif sides == "short":
        kw = dict(entries=False, exits=False, short_entries=S, short_exits=False)
    o, hi, lo, c = (h[k].to_numpy()[:, None] for k in ("o", "h", "l", "c"))      # one price column for all rule sets
    pf = vbt.Portfolio.from_signals(
        close=c, open=o, high=hi, low=lo,
        size=size, size_type="value", sl_stop=stop, sl_trail=True,
        adjust_sl_func_nb=_chandelier(),
        adjust_sl_args=(atr, m.astype(np.float64), np.full(cols, np.nan), np.full(cols, -1, dtype=np.int64)),
        stop_exit_price="StopMarket", upon_opposite_entry="ignore",
        fees=FEE, slippage=SLIP, init_cash=1e9, freq="1h", **kw)
    return pf.trades.values                             # the structured array of trade records


def run_plain(h: pd.DataFrame, L: np.ndarray, S: np.ndarray, stop: np.ndarray, atr: np.ndarray, m: float) -> list:
    """The same rules for one column in a plain loop: the cross-check of run_vbt.
    Rows of (direction 0 long / 1 short, entry bar, entry price, exit bar, exit price, coins, profit, open)."""
    o, hi, lo, c = (h[k].tolist() for k in ("o", "h", "l", "c"))
    L, S, stop, atr = L.tolist(), S.tolist(), stop.tolist(), atr.tolist()
    out, side = [], 0
    entry_i = coins = entry_px = entry_fee = level = best = 0.0
    for i in range(len(c)):
        if side:
            a = atr[i - 1]
            level = max(level, best - m * a) if side > 0 else min(level, best + m * a)
            px = None
            if (side > 0 and o[i] <= level) or (side < 0 and o[i] >= level):
                px = o[i]                               # opened through the stop: filled at the open
            elif lo[i] <= level <= hi[i]:
                px = level
            if px is not None:
                fill = px * (1.0 - side * SLIP)
                profit = side * coins * (fill - entry_px) - entry_fee - coins * fill * FEE
                out.append((0 if side > 0 else 1, int(entry_i), entry_px, i, fill, coins, profit, False))
                side = 0
                continue                                # a stop comes first: no new entry in the same hour
            best = max(best, hi[i]) if side > 0 else min(best, lo[i])
            continue
        want = 1 if L[i] else (-1 if S[i] else 0)
        if L[i] and S[i]:
            want = 0
        if want and stop[i] > 0:
            side, entry_i, best = want, i, c[i]
            coins = RISK_USD / stop[i] / c[i]
            entry_px = c[i] * (1.0 + side * SLIP)
            entry_fee = coins * entry_px * FEE
            level = c[i] * (1.0 - side * stop[i])
    if side:
        profit = side * coins * (c[-1] - entry_px) - entry_fee
        out.append((0 if side > 0 else 1, int(entry_i), entry_px, len(c) - 1, c[-1], coins, profit, True))
    return out


# ---------------------------------------------------------------- one account, every coin

def _plan(side: int, px: float, stop: float, sym: str, book: dict) -> tuple | None:
    """(leverage, coins, entry fill, planned loss) as ctmc/perps/risk.py plans a fit_leverage trade: the
    highest rung the coin allows whose planned loss fits and whose stop sits at most half way to liquidation."""
    fill = px * (1.0 + side * SLIP)
    stop_fill = stop * (1.0 - side * SLIP)
    mmr = PERPS_DEFAULTS["maintenance_margin"][sym]
    for lev in book["ladder"]:
        if lev > PERPS_DEFAULTS["max_leverage"][sym]:
            continue
        coins = book["margin"] * lev / fill
        planned = coins * side * (fill - stop_fill) + coins * (fill + stop_fill) * FEE
        liq = max(0.0, fill * (1.0 - side / lev) / (1.0 - side * mmr))
        if side * (stop - liq) > 0 and abs(fill - stop) <= abs(fill - liq) / book["liq_buffer"] \
                and planned <= book["max_loss"]:
            return lev, coins, fill, planned
    return None


def portfolio(frames: dict, tf: str, n: int, filt: str, k: float, m: float, *, atr_n: int = ATR_N,
              seed: int | None = None, floor_r: float = 0.0, **limits) -> tuple[pd.DataFrame, dict]:
    """The same rules on every coin at once, in one account with a book's limits (BOOK, overridden by
    `limits`). Returns the trades and the account's figures; R is each trade's own planned loss.

    Differences from study(): the size is $100 of margin at the leverage that fits (not an equal loss), a
    signal is skipped while the account is full or out of free margin, and a skipped coin may enter on a
    later signal. Coins are tried in the order of the desk's coin list, or with `seed` in a random order
    at every bar (the bot ranks them by score, which this study does not have). With `floor_r` the trail
    never sits closer to the best price than that many times the trade's own stop distance (the bot's
    exits.min_trail_r)."""
    book = {**BOOK, **limits}
    btc = frames["BTC"][0] if "BTC" in frames else None
    start = min(h.index[0] for h, _ in frames.values())
    end = max(h.index[-1] for h, _ in frames.values())
    hours = int((end - start) / pd.Timedelta(hours=1)) + 1
    data = {}
    for sym in [s for s in SYMBOLS if s in frames]:
        h, fund = frames[sym]
        L, S, atr = signals(h, tf, n, filt, btc, atr_n)
        data[sym] = dict(off=int((h.index[0] - start) / pd.Timedelta(hours=1)), n=len(h),
                         o=h["o"].tolist(), h=h["h"].tolist(), l=h["l"].tolist(), c=h["c"].tolist(),
                         L=L.tolist(), S=S.tolist(), atr=atr.tolist(),
                         cum=np.cumsum(fund.to_numpy() * h["o"].to_numpy()).tolist())
    order = list(data)
    rng = random.Random(seed) if seed is not None else None
    open_: dict[str, dict] = {}
    trades, skipped = [], {"full": 0, "same_side": 0, "stop_too_wide": 0, "margin": 0}
    realized = topups = 0.0
    peak = low = 0.0                                    # of profit marked to market, for the drawdown
    worst_dd = 0.0
    most_open = 0

    def close(sym: str, p: dict, i: int, px: float, still_open: bool) -> None:
        nonlocal realized, topups
        d = data[sym]
        fill = px if still_open else px * (1.0 - p["side"] * SLIP)
        funding = p["side"] * p["coins"] * (d["cum"][i] - d["cum"][p["i"]])
        pnl = p["side"] * p["coins"] * (fill - p["fill"]) - p["fee"] - (0.0 if still_open else p["coins"] * fill * FEE) - funding
        trades.append(dict(symbol=sym, dir=0 if p["side"] > 0 else 1, entry=start + pd.Timedelta(hours=d["off"] + p["i"]),
                           exit=start + pd.Timedelta(hours=d["off"] + i), days=(i - p["i"]) / 24.0, lev=p["lev"],
                           stop_pct=p["stop_pct"], planned=p["planned"], pnl=pnl, r=pnl / p["planned"], open=still_open))
        if not still_open:
            realized += pnl
            cash = book["equity"] + topups + realized
            if book["refill_below"] is not None and cash < book["refill_below"]:
                topups += np.ceil((book["refill_below"] - cash) / book["refill"]) * book["refill"]

    for t in range(hours):
        stopped = set()
        for sym in list(open_):
            p, d = open_[sym], data[sym]
            i = t - d["off"]
            if i >= d["n"]:
                continue
            a = d["atr"][i - 1]
            if a == a:
                gap = max(m * a, floor_r * p["r_dist"])
                p["level"] = max(p["level"], p["best"] - gap) if p["side"] > 0 else min(p["level"], p["best"] + gap)
            px = None
            if (p["side"] > 0 and d["o"][i] <= p["level"]) or (p["side"] < 0 and d["o"][i] >= p["level"]):
                px = d["o"][i]
            elif d["l"][i] <= p["level"] <= d["h"][i]:
                px = p["level"]
            if px is not None:
                close(sym, p, i, px, False)
                del open_[sym]
                stopped.add(sym)
            else:
                p["best"] = max(p["best"], d["h"][i]) if p["side"] > 0 else min(p["best"], d["l"][i])
        if rng is not None:
            rng.shuffle(order)
        for sym in order:
            d = data[sym]
            i = t - d["off"]
            if sym in open_ or sym in stopped or not 0 <= i < d["n"] or d["L"][i] == d["S"][i]:
                continue
            side = 1 if d["L"][i] else -1
            a, px = d["atr"][i], d["c"][i]
            if not a == a or a <= 0:
                continue
            if len(open_) >= book["max_open"]:
                skipped["full"] += 1
                continue
            if sum(1 for q in open_.values() if q["side"] == side) >= book["max_same"]:
                skipped["same_side"] += 1
                continue
            stop = px - side * k * a
            plan = _plan(side, px, stop, sym, book) if stop > 0 else None
            if plan is None:
                skipped["stop_too_wide"] += 1
                continue
            lev, coins, fill, planned = plan
            fee = coins * fill * FEE
            free = book["equity"] + topups + realized - sum(q["margin"] + q["fee"] for q in open_.values())
            if book["margin"] + fee > free:
                skipped["margin"] += 1
                continue
            open_[sym] = dict(side=side, i=i, fill=fill, coins=coins, fee=fee, lev=lev, planned=planned,
                              margin=book["margin"], level=stop, best=px, stop_pct=k * a / px,
                              r_dist=abs(fill - stop))
        most_open = max(most_open, len(open_))
        marked = realized
        for sym, p in open_.items():
            d = data[sym]
            i = min(t - d["off"], d["n"] - 1)
            marked += p["side"] * p["coins"] * (d["c"][i] - p["fill"]) - p["fee"] \
                - p["side"] * p["coins"] * (d["cum"][i] - d["cum"][p["i"]])
        peak = max(peak, marked)
        if peak - marked > worst_dd:
            worst_dd, low = peak - marked, marked
    for sym, p in open_.items():
        d = data[sym]
        close(sym, p, d["n"] - 1, d["c"][-1], True)
    tr = pd.DataFrame(trades).sort_values("entry").reset_index(drop=True)
    return tr, dict(profit=float(tr["pnl"].sum()), realized=realized, worst_drawdown=worst_dd, drawdown_low=low,
                    topups=float(topups), most_open=most_open, skipped=skipped)


# ---------------------------------------------------------------- study

def columns(tf: str) -> list[dict]:
    g = GRID[tf]
    return [dict(tf=tf, n=n, filt=f, k=k, m=m) for n, f, k, m in itertools.product(g["n"], g["filt"], g["k"], g["m"])]


def study(frames: dict, tf: str, sides: str = "both") -> pd.DataFrame:
    """Every trade of every rule set of `tf` on every coin, one row each, funding included."""
    cols = columns(tf)
    btc = frames["BTC"][0] if "BTC" in frames else None
    rows = []
    for sym, (h, fund) in frames.items():
        sig = {(n, f): signals(h, tf, n, f, btc) for n in GRID[tf]["n"] for f in GRID[tf]["filt"]}
        L = np.column_stack([sig[c["n"], c["filt"]][0] for c in cols])
        S = np.column_stack([sig[c["n"], c["filt"]][1] for c in cols])
        atr = sig[cols[0]["n"], cols[0]["filt"]][2]
        close = h["c"].to_numpy()
        stop = np.column_stack([np.where(L[:, j] | S[:, j], c["k"] * atr / close, np.nan) for j, c in enumerate(cols)])
        rec = run_vbt(h, L, S, stop, atr, np.array([c["m"] for c in cols]), sides)
        cum = np.cumsum(fund.to_numpy() * h["o"].to_numpy())           # funding per coin held, cumulative
        t = pd.DataFrame({"col": rec["col"], "dir": rec["direction"], "entry_i": rec["entry_idx"],
                          "exit_i": rec["exit_idx"], "entry_px": rec["entry_price"], "exit_px": rec["exit_price"],
                          "coins": rec["size"], "gross": rec["pnl"], "open": rec["status"] == 0})
        sign = np.where(t["dir"] == 0, 1.0, -1.0)
        t["funding"] = sign * t["coins"] * (cum[t["exit_i"]] - cum[t["entry_i"]])     # a long pays a positive rate
        t["r"] = (t["gross"] - t["funding"]) / RISK_USD
        t["r_gross"] = t["gross"] / RISK_USD
        t["symbol"] = sym
        t["entry"] = h.index[t["entry_i"]]
        t["exit"] = h.index[t["exit_i"]]
        t["days"] = (t["exit_i"] - t["entry_i"]) / 24.0
        rows.append(t)
    out = pd.concat(rows, ignore_index=True)
    meta = pd.DataFrame(cols)
    return out.join(meta, on="col")


def check(frames: dict, tf: str, symbols: list[str], every: int = 7) -> int:
    """Replay every `every`-th rule set of `tf` on `symbols` through run_plain; the count of trades compared."""
    cols = columns(tf)
    btc = frames["BTC"][0]
    compared = 0
    for sym in symbols:
        h, _ = frames[sym]
        for j in range(0, len(cols), every):
            c = cols[j]
            L, S, atr = signals(h, tf, c["n"], c["filt"], btc)
            stop = np.where(L | S, c["k"] * atr / h["c"].to_numpy(), np.nan)
            rec = run_vbt(h, L[:, None], S[:, None], stop[:, None], atr, np.array([c["m"]]))
            ref = run_plain(h, L, S, stop, atr, c["m"])
            if len(rec) != len(ref):
                raise SystemExit(f"check failed: {sym} {c}: vectorbt {len(rec)} trades, plain loop {len(ref)}")
            for a, b in zip(rec, ref):
                same = (a["direction"] == b[0] and a["entry_idx"] == b[1] and a["exit_idx"] == b[3]
                        and np.isclose(a["entry_price"], b[2], rtol=1e-9) and np.isclose(a["exit_price"], b[4], rtol=1e-9)
                        and np.isclose(a["pnl"], b[6], rtol=1e-6, atol=1e-6))
                if not same:
                    raise SystemExit(f"check failed: {sym} {c}: vectorbt {a} != plain loop {b}")
            compared += len(ref)
    return compared


def summary(t: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    g = t.groupby(by, sort=True)
    out = g.agg(trades=("r", "size"), total_r=("r", "sum"), avg_r=("r", "mean"),
                win=("r", lambda s: float((s > 0).mean())), days=("days", "median"),
                best_r=("r", "max"), funding_r=("funding", lambda s: float(s.sum() / RISK_USD)))
    wins = g["r"].apply(lambda s: s[s > 0].sum())
    losses = g["r"].apply(lambda s: -s[s < 0].sum())
    out["pf"] = wins / losses.replace(0.0, np.nan)
    return out


def book_report(tr: pd.DataFrame, acc: dict, rule: dict) -> dict:
    """The figures of one portfolio() run of `rule` that setups/README.md quotes. Money is after fees, slippage
    and funding; a trade still open at the end counts at its last price; months and years are those of the exit."""
    done = tr[~tr["open"]].sort_values("exit")
    win, loss = done[done["pnl"] > 0], done[done["pnl"] <= 0]
    months = done.set_index("exit")["pnl"].resample("MS").sum()
    curve = done["pnl"].cumsum().to_numpy()
    when = done["exit"].to_numpy()
    under = longest = pd.Timedelta(0)
    peak, peak_at = 0.0, when[0] if len(when) else None
    for value, at in zip(curve, when):
        if value > peak:
            peak, peak_at = value, at
        under = pd.Timedelta(at - peak_at)
        longest = max(longest, under)
    streak = worst_streak = 0
    for pnl in done["pnl"]:
        streak = streak + 1 if pnl <= 0 else 0
        worst_streak = max(worst_streak, streak)
    ranked = tr.sort_values("pnl", ascending=False)
    best = ranked.iloc[0]
    total = float(tr["pnl"].sum())
    return {
        "rule": rule, "book": {k: list(v) if isinstance(v, tuple) else v for k, v in BOOK.items()},
        "first_entry": str(tr["entry"].min()), "last_exit": str(tr["exit"].max()),
        "trades": int(len(tr)), "still_open": int(tr["open"].sum()),
        "net_usd": round(total, 2), "total_r": round(float(tr["r"].sum()), 1),
        "long_usd": round(float(tr.loc[tr["dir"] == 0, "pnl"].sum()), 2),
        "short_usd": round(float(tr.loc[tr["dir"] == 1, "pnl"].sum()), 2),
        "win_rate": round(float(len(win) / len(done)), 4),
        "avg_win_r": round(float(win["r"].mean()), 2), "avg_loss_r": round(float(loss["r"].mean()), 2),
        "hold_days": {"median": round(float(done["days"].median()), 1), "winners": round(float(win["days"].median()), 1),
                      "losers": round(float(loss["days"].median()), 1), "longest": round(float(tr["days"].max()), 1)},
        "stop_pct_median": round(float(tr["stop_pct"].median()), 4), "leverage_median": float(tr["lev"].median()),
        "by_year": {str(y): round(float(v), 2) for y, v in done.groupby(done["exit"].dt.year)["pnl"].sum().items()},
        "months": {"all": int(len(months)), "lost": int((months < 0).sum()), "worst_usd": round(float(months.min()), 2),
                   "best_usd": round(float(months.max()), 2)},
        "longest_under_water_days": int(longest.days), "longest_losing_streak": int(worst_streak),
        "top10_share": round(float(ranked["pnl"].head(10).sum() / total), 3),
        "net_without_top30_usd": round(float(total - ranked["pnl"].head(30).sum()), 2),
        "best_trade": {"symbol": best["symbol"], "side": "long" if best["dir"] == 0 else "short",
                       "entry": str(best["entry"]), "exit": str(best["exit"]), "usd": round(float(best["pnl"]), 2),
                       "r": round(float(best["r"]), 1)},
        "worst_drawdown_usd": round(float(acc["worst_drawdown"]), 2), "topups_usd": round(float(acc["topups"]), 2),
        "most_open": int(acc["most_open"]), "skipped": acc["skipped"],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", type=Path, default=Path("data/history"))
    ap.add_argument("--cache", type=Path)
    ap.add_argument("--out", type=Path, default=Path("research/out/long_hold"))
    ap.add_argument("--start", default="2019-09-01")
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--symbols", default=",".join(SYMBOLS))
    ap.add_argument("--no-fetch", action="store_true", help="use the files already in --data")
    ap.add_argument("--check", action="store_true", help="compare vectorbt with the plain loop first")
    ap.add_argument("--book", nargs="?", const="swing", choices=list(BOOK_RULES),
                    help="only the rule of that long-hold book of the desk, in one account (default: swing)")
    args = ap.parse_args()
    symbols = [s for s in args.symbols.split(",") if s]
    frames = load(args.data, args.cache, symbols, date.fromisoformat(args.start), date.fromisoformat(args.end),
                  not args.no_fetch)
    args.out.mkdir(parents=True, exist_ok=True)
    if args.book:
        rule = dict(BOOK_RULES[args.book])
        tr, acc = portfolio(frames, rule.pop("tf"), rule.pop("n"), rule.pop("filt"), rule.pop("k"), rule.pop("m"), **rule)
        report = book_report(tr, acc, BOOK_RULES[args.book])
        tr.to_csv(args.out / f"book_{args.book}_trades.csv", index=False)
        (args.out / f"book_{args.book}.json").write_text(json.dumps(report, indent=1))
        print(json.dumps(report, indent=1))
        return
    if args.check:
        for tf in GRID:
            n = check(frames, tf, [s for s in ("BTC", "DOGE", "WIF") if s in frames])
            print(f"check {tf}: vectorbt and the plain loop agree on {n} trades")
    for tf in GRID:
        t = study(frames, tf)
        t.to_csv(args.out / f"trades_{tf}.csv.gz", index=False)
        t["period"] = np.where(t["entry"] < SPLIT, "before 2024", "2024 on")
        s = summary(t, ["n", "filt", "k", "m", "period"]).reset_index()
        s.to_csv(args.out / f"grid_{tf}.csv", index=False)
        print(f"\n{tf}: {len(t)} trades over {len(columns(tf))} rule sets")
        print(s.pivot_table(index=["n", "filt", "k", "m"], columns="period", values=["trades", "avg_r", "total_r"])
              .round(2).to_string())
    (args.out / "meta.json").write_text(json.dumps({"fee": FEE, "slip": SLIP, "risk_usd": RISK_USD, "atr_n": ATR_N,
                                                    "ema_n": EMA_N, "split": str(SPLIT), "grid": GRID}, indent=1))


if __name__ == "__main__":
    main()
