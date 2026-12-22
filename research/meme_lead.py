"""How closely, how hard and how late do the meme perps follow the coin they are paired with?

Reads the 1m candles `perps download` fetched and prints one table per question:
  beta   the meme's move per 1% move of its leader (5m and 1h), and the same for falling leaders only
  lag    correlation of the meme's 1m return with the leader's return k minutes earlier (k < 0: the meme led)
  after  what the meme did in the 5 minutes AFTER a hard 5-minute leader move, in that move's direction
With --volumes it also ranks Hyperliquid's perps by 24h dollar volume (one public request).

    python research/meme_lead.py --data ~/ctmc-history [--volumes]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ctmc.perps.history import pair, read_klines  # noqa: E402

PAIRS = (("DOGE", "BTC"), ("DOGE", "SOL"), ("kPEPE", "ETH"), ("kPEPE", "SOL"), ("WIF", "SOL"), ("WIF", "BTC"),
         ("FARTCOIN", "SOL"), ("FARTCOIN", "BTC"), ("TRUMP", "SOL"), ("TRUMP", "BTC"))
LAGS = range(-3, 6)
HARD_ATR = 0.5                  # the size of leader move strategy.leader_push_atr acts on


def closes(data: Path, symbol: str) -> dict[int, tuple[float, float, float]]:
    p = pair(symbol)
    files = [*data.glob(f"monthly/klines/{p}/1m/*.zip"), *data.glob(f"daily/klines/{p}/1m/*.zip")]
    return {b.t: (b.h, b.l, b.c) for b in read_klines(files)}


def rets(px: dict, times: list[int], step_min: int) -> dict[int, float]:
    """Log return of the step ending with the bar opened at t; only where both ends exist."""
    back = step_min * 60
    return {t: math.log(px[t][2] / px[t - back][2]) for t in times if t - back in px}


def corr_beta(xs: list[float], ys: list[float]) -> tuple[float, float]:
    n = len(xs)
    if n < 30:
        return math.nan, math.nan
    mx, my = math.fsum(xs) / n, math.fsum(ys) / n
    sxx = math.fsum((x - mx) ** 2 for x in xs)
    syy = math.fsum((y - my) ** 2 for y in ys)
    sxy = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return (sxy / math.sqrt(sxx * syy), sxy / sxx) if sxx > 0 and syy > 0 else (math.nan, math.nan)


def median(v: list[float]) -> float:
    s = sorted(v)
    return math.nan if not s else (s[len(s) // 2] + s[(len(s) - 1) // 2]) / 2


def atr15(px: dict) -> dict[int, float]:
    """A plain 14-bar mean of 15m high-low ranges, as a share of price, keyed by the time it is known."""
    rows: dict[int, list] = {}
    for t, (h, l, c) in sorted(px.items()):
        r = rows.setdefault(t // 900 * 900, [h, l, c])
        r[0], r[1], r[2] = max(r[0], h), min(r[1], l), c
    keys = sorted(rows)
    out = {}
    for i in range(14, len(keys) + 1):
        part = [rows[k] for k in keys[i - 14:i]]
        out[keys[i - 1] + 900] = sum((h - l) / c for h, l, c in part) / 14
    return out


def report(data: Path) -> None:
    px = {s: closes(data, s) for s in sorted({s for p in PAIRS for s in p})}
    print("BETA  meme % move per 1% leader move (correlation in brackets)")
    print(f"{'meme':<9}{'leader':<8}{'5m':>14}{'1h':>14}{'1h, leader falling':>22}")
    for meme, lead in PAIRS:
        both = sorted(px[meme].keys() & px[lead].keys())
        cells = []
        for step, only_down in ((5, False), (60, False), (60, True)):
            grid = [t for t in both if (t + 60) % (step * 60) == 0]
            m, l = rets(px[meme], grid, step), rets(px[lead], grid, step)
            ts = [t for t in grid if t in m and t in l and (not only_down or l[t] < 0)]
            c, b = corr_beta([l[t] for t in ts], [m[t] for t in ts])
            cells.append(f"{b:.2f} ({c:.2f})")
        print(f"{meme:<9}{lead:<8}{cells[0]:>14}{cells[1]:>14}{cells[2]:>22}")

    print("\nLAG  correlation of the meme's 1m return with the leader's return k minutes earlier")
    print(f"{'meme':<9}{'leader':<8}" + "".join(f"{'k=' + str(k):>8}" for k in LAGS))
    for meme, lead in PAIRS:
        times = sorted(px[meme].keys() & px[lead].keys())
        m, l = rets(px[meme], times, 1), rets(px[lead], times, 1)
        row = []
        for k in LAGS:
            ts = [t for t in m if t - k * 60 in l]
            row.append(corr_beta([l[t - k * 60] for t in ts], [m[t] for t in ts])[0])
        print(f"{meme:<9}{lead:<8}" + "".join(f"{c:>8.3f}" for c in row))

    print(f"\nAFTER  the meme's next 5 minutes, in the leader's direction, after a 5m leader move >= {HARD_ATR} ATR(15m)")
    print(f"{'meme':<9}{'leader':<8}{'moves':>7}{'same way':>10}{'mean bps':>10}{'median':>8}{'meme in the move':>18}")
    for meme, lead in PAIRS:
        unit = atr15(px[lead])
        grid = sorted(t for t in px[meme].keys() & px[lead].keys() if (t + 60) % 300 == 0)
        m, l = rets(px[meme], grid, 5), rets(px[lead], grid, 5)
        nxt, now = [], []
        for t in grid:
            u = unit.get((t + 60) // 900 * 900)
            if u is None or t not in l or t not in m or t + 300 not in m or abs(l[t]) < HARD_ATR * u:
                continue
            way = 1 if l[t] > 0 else -1
            nxt.append(1e4 * way * m[t + 300])
            now.append(m[t] / l[t])
        n = len(nxt)
        if n:
            print(f"{meme:<9}{lead:<8}{n:>7}{sum(x > 0 for x in nxt) / n:>10.0%}{sum(nxt) / n:>10.1f}"
                  f"{median(nxt):>8.1f}{median(now):>17.2f}x")


def volumes() -> None:
    req = urllib.request.Request("https://api.hyperliquid.xyz/info", method="POST",
                                 data=json.dumps({"type": "metaAndAssetCtxs"}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        meta, ctxs = json.load(resp)
    rows = [(float(c["dayNtlVlm"]), u["name"], u["maxLeverage"], float(c["openInterest"]) * float(c["markPx"]))
            for u, c in zip(meta["universe"], ctxs) if not u.get("isDelisted") and c.get("markPx")]
    print("\nHYPERLIQUID PERPS by 24h volume")
    print(f"{'#':>3} {'coin':<12}{'24h volume':>16}{'open interest':>16}{'max lev':>9}")
    for i, (vol, name, lev, oi) in enumerate(sorted(rows, reverse=True)[:70], 1):
        print(f"{i:>3} {name:<12}{vol:>16,.0f}{oi:>16,.0f}{lev:>8}x")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--volumes", action="store_true")
    a = ap.parse_args()
    report(a.data.expanduser())
    if a.volumes:
        volumes()
