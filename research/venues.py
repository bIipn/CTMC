"""Which perps could the desk trade next? One table of Hyperliquid's busiest perps with what the desk needs
to know about each: volume, leverage ceiling, price step, the OKX contract size, and whether Binance publishes
the 1m history a backtest needs. Public data only; no keys.

    python research/venues.py [--top 45] [--month 2026-08]
"""
from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request

HL = "https://api.hyperliquid.xyz/info"
OKX = "https://www.okx.com/api/v5/public/instruments?instType=SWAP"
VISION = "https://data.binance.vision/data/futures/um/monthly/klines/{p}/1m/{p}-1m-{m}.zip"
AGENT = {"User-Agent": "Mozilla/5.0"}


def fetch(url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers={**AGENT, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def has_history(pair: str, month: str) -> str:
    try:
        with urllib.request.urlopen(urllib.request.Request(VISION.format(p=pair, m=month), method="HEAD",
                                                           headers=AGENT), timeout=30):
            return "yes"
    except urllib.error.HTTPError as exc:
        return "no" if exc.code == 404 else f"http {exc.code}"
    except OSError as exc:
        return type(exc).__name__


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--top", type=int, default=45)
    ap.add_argument("--month", default="2026-08")
    a = ap.parse_args()
    meta, ctxs = fetch(HL, {"type": "metaAndAssetCtxs"})
    try:
        okx = {r["instId"]: r for r in fetch(OKX)["data"]}
    except OSError as exc:
        print("OKX did not answer:", exc)
        okx = {}
    rows = [(float(c.get("dayNtlVlm") or 0), u, c) for u, c in zip(meta["universe"], ctxs) if not u.get("isDelisted")]
    rows.sort(key=lambda r: -r[0])
    print(f"{'coin':<11}{'24h volume':>13}{'max lev':>9}{'price':>14}{'size dp':>9}{'OKX ctVal':>12}"
          f"{'OKX tick':>12}  Binance {a.month}")
    for volume, u, c in rows[:a.top]:
        name = u["name"]
        kilo = name.startswith("k") and name[1:].isupper()
        base = name[1:] if kilo else name
        inst = okx.get(f"{base}-USDT-SWAP", {})
        pair = ("1000" if kilo else "") + base + "USDT"
        print(f"{name:<11}{volume / 1e6:>12,.1f}M{u['maxLeverage']:>8}x{c['markPx']:>14}{u['szDecimals']:>9}"
              f"{inst.get('ctVal', '-'):>12}{inst.get('tickSz', '-'):>12}  {has_history(pair, a.month)}")


if __name__ == "__main__":
    main()
