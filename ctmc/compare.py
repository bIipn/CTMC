"""Chronological fixed-horizon sensitivity study on the local candidate journal."""
import json
from pathlib import Path
import sqlite3
import math

from ctmc.config import load, paper_config


def replay(rows, cfg, start):
    """One-day holding benchmark. Never use a future mark to determine eligibility."""
    b, ex, checks = cfg["bankroll"], cfg["execution"], cfg["checks"]
    cash = peak = day_open = float(start)
    locked = high_profit = worst = 0.
    day = None
    held = {}
    report = dict(start=start, entries=0, cost_skips=0, risk_skips=0, missing=0, unquoted=0, deaths=0)
    events = []
    for i, r in enumerate(rows):
        events.extend([(r["ts"], 1, i), (r["ts"]+86400, 0, i)])
    for ts, buy, i in sorted(events):
        row = rows[i]
        equity = cash + sum(held.values())
        if day != int(ts//86400):
            day, day_open = int(ts//86400), equity
        fee = ex["network_fee_usd"]
        if buy:
            available = equity - locked
            stake = min(available * b["max_position_pct"]/100,
                        available * b["max_committed_pct"]/100 - sum(held.values()),
                        cash - locked - available*b["reserve_pct"]/100 - fee,
                        row["trip_usd"] or 0, b["max_position_usd"] or math.inf)
            if row["trip_pct"] is None or not row["trip_usd"]:
                report["unquoted"] += 1
                continue
            if (stake < b["min_order_usd"] or len(held) >= b["max_open_positions"]
                    or any(rows[k]["mint"] == row["mint"] for k in held)
                    or equity <= day_open*(1-b["daily_loss_limit_pct"]/100)):
                report["risk_skips"] += 1
                continue
            if row["trip_pct"] + fee*checks["expected_transactions"]*100/stake > checks["max_total_cost_pct"]:
                report["cost_skips"] += 1
                continue
            cash -= stake+fee
            held[i] = stake
            report["entries"] += 1
        elif i in held:
            stake = held.pop(i)
            m = row["m_24h"]
            if row["t_dead"] is not None and row["t_dead"] <= 86400:
                m = 0
                report["deaths"] += 1
            elif m is None or row["suspect"] or row["gappy"]:
                report["missing"] += 1
                m = 0  # stress assumption, never discard a loser
            cash += max(0, stake*m*(1-row["trip_pct"]/100) - fee)
            equity = cash + sum(held.values())
            profit = equity - start
            sweep = (profit-high_profit)*cfg["vault"]["sweep_pct"]/100
            if cfg["vault"]["enabled"] and sweep >= cfg["vault"]["min_sweep_usd"]:
                locked += min(sweep, max(0, cash-locked))
                high_profit = profit
        equity = cash + sum(held.values())
        peak = max(peak, equity)
        worst = max(worst, 1-equity/peak)
    return dict(report, end=round(cash, 2), drawdown_pct=round(worst*100, 2))


def main():
    cfg = paper_config(load())
    path = Path("data/paper-candidates.sqlite")
    if not path.exists():
        raise SystemExit("No paper journal yet. Collect observations first.")
    with sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT c.*,o.m_24h,o.t_dead,o.suspect,o.gappy
            FROM candidates c LEFT JOIN outcomes o ON c.id=o.cand_id
            WHERE c.mode='paper' AND c.vetted=1 AND c.is_first=1
            AND (c.decision IN ('buy','shadow') OR c.failed='["size.cost"]')
            AND c.ts<=unixepoch()-86400 ORDER BY c.ts,c.id""").fetchall()
    print("24h cost sensitivity only. Missing quotes skipped. Missing or suspect exits stressed to zero.")
    for lane in [None]+sorted({r["lane"] for r in rows}):
        sample = [r for r in rows if lane is None or r["lane"] == lane]
        print(json.dumps({"lane": lane or "combined", "signals": len(sample),
                          "portfolios": [replay(sample, cfg, n) for n in (500, 2000)]}))


if __name__ == "__main__":
    main()
