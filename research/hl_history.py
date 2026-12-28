"""What Hyperliquid's public API still knows about every perp it ever listed, delisted ones included, day by day:
daily candles, funding added up per day, and what a small market order costs right now. Three small files a study can
read offline. Public data only; no keys, no orders.

    python research/hl_history.py --out out [--minutes 330] [--usd 300] [--before FOLDER]

Funding takes the longest (one page is 500 hours), so it goes last and in the order of the coins' trading volume.
A run that is out of time keeps what it has and names the coins it did not reach in left.json. The next one carries on
from there with that run's folder as --before: it takes over the funding read so far and reads the other coins'.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

URL = "https://api.hyperliquid.xyz/info"
START = 1_672_531_200_000                 # 2023-01-01 UTC: before the exchange's first candle
HOUR = 3_600_000
PAGE = 500                                # rows in one fundingHistory answer
PER_MINUTE = 1_050                        # the documented limit is 1,200 weight a minute for one address
BOOKS_EVERY = 45 * 60.0                   # seconds between two readings of the order books


class Budget:
    """Keeps the requests of the last minute under the exchange's limit."""

    def __init__(self, per_minute: float = PER_MINUTE, clock=time.monotonic, sleep=time.sleep):
        self.per_minute, self.clock, self.sleep = per_minute, clock, sleep
        self.spent: deque = deque()

    def spend(self, weight: float) -> None:
        while True:
            now = self.clock()
            while self.spent and self.spent[0][0] <= now - 60.0:
                self.spent.popleft()
            if not self.spent or sum(w for _, w in self.spent) + weight <= self.per_minute:
                break
            self.sleep(self.spent[0][0] + 60.0 - now)
        self.spent.append((self.clock(), weight))


def post(body: dict):
    """One question to the info endpoint, asked again when the exchange is busy."""
    data = json.dumps(body).encode()
    for i in range(8):
        try:
            req = urllib.request.Request(URL, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504):
                raise
        except OSError:
            pass
        time.sleep(5.0 * (i + 1))
    raise SystemExit(f"Hyperliquid did not answer: {body}")


def day_of(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def coins(answer) -> list[dict]:
    """Every perp of metaAndAssetCtxs in the exchange's own order, with what an order needs to know."""
    meta, ctxs = answer
    num = lambda v: float(v) if v is not None else None                      # noqa: E731
    return [{"coin": u["name"], "delisted": bool(u.get("isDelisted")), "max_leverage": u["maxLeverage"],
             "size_decimals": u["szDecimals"], "day_volume": num(c.get("dayNtlVlm")), "price": num(c.get("markPx")),
             "open_interest": num(c.get("openInterest")), "funding": num(c.get("funding"))}
            for u, c in zip(meta["universe"], ctxs)]


def funding_days(api, budget: Budget, coin: str, start: int, end: int) -> list[tuple[str, float, int]]:
    """(day, funding of the day added up, hours seen), oldest first."""
    days: dict[str, list[float]] = {}
    while start < end:
        budget.spend(20 + PAGE / 20)
        rows = api({"type": "fundingHistory", "coin": coin, "startTime": start, "endTime": end})
        for r in rows:
            days.setdefault(day_of(r["time"]), []).append(float(r["fundingRate"]))
        if len(rows) < PAGE:
            break
        start = rows[-1]["time"] + 1
    return [(d, sum(v), len(v)) for d, v in sorted(days.items())]


def order_cost(book: dict, usd: float) -> dict | None:
    """What a market order of this many dollars pays against the middle of the book, in basis points; None for a
    side the book cannot fill."""
    bids, asks = ([(float(x["px"]), float(x["sz"])) for x in side] for side in book["levels"])
    if not bids or not asks:
        return None
    mid = (bids[0][0] + asks[0][0]) / 2

    def pays(levels, sign):
        left, units = usd, 0.0
        for px, size in levels:
            take = min(left, px * size)
            units += take / px
            left -= take
            if left <= 1e-9:
                return round(sign * (usd / units / mid - 1) * 1e4, 3)
        return None

    return {"mid": mid, "half_spread_bps": round((asks[0][0] - bids[0][0]) / 2 / mid * 1e4, 3),
            "buy_bps": pays(asks, 1), "sell_bps": pays(bids, -1)}


class Table:
    """A gzipped CSV that is complete after every write, so a run cut short leaves a readable file."""

    def __init__(self, path: Path, *columns: str):
        self.path = path
        self._add([columns], "wt")

    def _add(self, rows, mode: str = "at") -> None:
        with gzip.open(self.path, mode, encoding="utf-8", newline="") as f:
            csv.writer(f, lineterminator="\n").writerows(rows)

    def add(self, rows) -> None:
        rows = list(rows)
        if rows:
            self._add(rows)


def run(api, out: Path, *, minutes: float, now: int, usd: float, before: Path | None = None,
        clock=time.monotonic, sleep=time.sleep) -> list[str]:
    """Saves everything under `out` and returns the coins whose funding it had no time for. The funding that the
    earlier run in `before` has read is taken over as it is."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    ends = clock() + minutes * 60
    budget = Budget(clock=clock, sleep=sleep)
    budget.spend(20)
    listed = coins(api({"type": "metaAndAssetCtxs"}))
    (out / "coins.json").write_text(json.dumps(listed, indent=1), encoding="utf-8")

    candles = Table(out / "candles.csv.gz", "coin", "day", "open", "high", "low", "close", "volume", "trades")
    first, traded = {}, {}
    for c in listed:
        coin = c["coin"]
        budget.spend(20 + (now - START) / HOUR / 24 / 60)
        rows = api({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d", "startTime": START, "endTime": now}})
        candles.add((coin, day_of(r["t"]), r["o"], r["h"], r["l"], r["c"], r["v"], r["n"]) for r in rows)
        if rows:
            first[coin] = rows[0]["t"]
            traded[coin] = median(float(r["c"]) * float(r["v"]) for r in rows)

    costs = Table(out / "order-costs.csv.gz", "time", "coin", "usd", "mid", "half_spread_bps", "buy_bps", "sell_bps")
    live = [c["coin"] for c in listed if not c["delisted"]]

    def read_books() -> None:
        rows = []
        for coin in live:
            budget.spend(2)
            cost = order_cost(api({"type": "l2Book", "coin": coin}), usd)
            if cost:
                rows.append((datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), coin, usd, *cost.values()))
        costs.add(rows)

    funding = Table(out / "funding.csv.gz", "coin", "day", "funding", "hours")
    todo = sorted(first, key=lambda c: -traded[c])
    if before:
        with gzip.open(Path(before) / "funding.csv.gz", "rt", encoding="utf-8", newline="") as f:
            read = list(csv.reader(f))[1:]                       # a coin is in it with all its days or not at all
        funding.add(read)
        todo = [coin for coin in todo if coin not in {row[0] for row in read}]
    read_books()
    books_read = clock()
    while todo and clock() < ends:
        coin = todo[0]
        funding.add((coin, d, f"{total:.10g}", hours) for d, total, hours in funding_days(api, budget, coin, first[coin], now))
        todo.pop(0)
        print(f"{coin}: funding saved, {len(todo)} coins to go", file=sys.stderr, flush=True)
        if clock() - books_read >= BOOKS_EVERY:
            read_books()
            books_read = clock()
    (out / "left.json").write_text(json.dumps(todo), encoding="utf-8")
    return todo


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--minutes", type=float, default=330)
    ap.add_argument("--usd", type=float, default=300, help="size of the market order whose cost is measured")
    ap.add_argument("--before", type=Path, help="the folder of an earlier run that was out of time")
    a = ap.parse_args()
    left = run(post, Path(a.out), minutes=a.minutes, now=int(time.time() * 1000), usd=a.usd, before=a.before)
    print("done" if not left else f"out of time, funding missing for {len(left)} coins: {' '.join(left)}")


if __name__ == "__main__":
    main()
