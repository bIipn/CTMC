"""Prospective Jupiter research. No broker or wallet. python -m ctmc.forward --help"""
import argparse
import asyncio
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from ctmc.constants import USDC, WSOL
from ctmc.data.jupiter import Jupiter, number, review

DB = Path("data/jupiter-study.sqlite")
HORIZONS = (300, 3600, 86400)
COST = .20   # assumed network fee per leg in USDC
HAIRCUT = .003  # adverse move on each quote in addition to embedded costs
STAKE = 40   # independent 2% scenario on 2,000 virtual USDC
GRACE = 180


def init(db):
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS observations(
        mint TEXT PRIMARY KEY, symbol TEXT, seen REAL, cap REAL, liquidity REAL,
        verified INTEGER, organic REAL, decision TEXT, source TEXT);
    CREATE TABLE IF NOT EXISTS entries(
        mint TEXT PRIMARY KEY, ts REAL, qty TEXT, price REAL, sol REAL, back REAL);
    CREATE TABLE IF NOT EXISTS results(
        mint TEXT, horizon INTEGER, ts REAL, back REAL, net REAL, sol_return REAL,
        status TEXT, PRIMARY KEY(mint,horizon));
    CREATE TABLE IF NOT EXISTS runs(ts REAL, status TEXT);
    """)


def candidate(t):
    reason = review(t)
    if reason:
        return reason
    if not 20000 <= number(t.get("mcap")) < 100_000_000:
        return "cap outside study"
    if number(t.get("liquidity")) < 75000:
        return "low liquidity"
    if number(t.get("organicScore")) < 60:
        return "organic score below 60"
    pct = (t.get("audit") or {}).get("topHoldersPercentage")
    if type(pct) not in (float, int) or not 0 <= pct <= 30:
        return "concentration unknown or above 30%"
    if number(t.get("holderCount")) < 200:
        return "insufficient holders"
    return ""


def stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def net(back):
    return back * (1-HAIRCUT)**2 - STAKE - 2*COST


async def enter(db, j, t, source):
    mint = t["id"]
    now = time.time()
    reason = candidate(t)
    with db:
        saved = db.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?,?,?,?,?)",
            (mint, str(t.get("symbol", ""))[:24], now, number(t.get("mcap")), number(t.get("liquidity")),
             int(t.get("isVerified") is True), number(t.get("organicScore")), reason or "pending", source))
    if not saved.rowcount or reason:
        return False
    try:
        px = await j.prices([mint, WSOL])
        if mint not in px or WSOL not in px:
            reason = "missing fresh price"
        else:
            qty = await j.quote(USDC, mint, STAKE*1_000_000)
            opened = time.time()
            back = await j.quote(mint, USDC, qty)/1e6
            if not 0.92 <= 1+net(back)/STAKE <= 1.01:
                reason = "round-trip outside cost bounds"
            elif time.time()-now > 30:
                reason = "entry timed out"
            else:
                with db:
                    db.execute("INSERT INTO entries VALUES(?,?,?,?,?,?)",
                               (mint, opened, str(qty), px[mint], px[WSOL], back))
                    db.execute("UPDATE observations SET decision='tracked' WHERE mint=?", (mint,))
                return True
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        reason = "quote unavailable: "+type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
            reason = "rate limited"
    with db:
        db.execute("UPDATE observations SET decision=? WHERE mint=?", (reason, mint))
    return False


async def settle(db, j):
    for horizon in HORIZONS:
        due = db.execute("""SELECT e.* FROM entries e WHERE e.ts+?<=?
            AND NOT EXISTS(SELECT 1 FROM results r WHERE r.mint=e.mint AND horizon=?) ORDER BY ts""",
            (horizon, time.time(), horizon)).fetchall()
        if not due:
            continue
        try:
            sol = (await j.prices([WSOL])).get(WSOL)
        except (ValueError, httpx.HTTPError):
            sol = None
        for r in due:
            deadline = r["ts"]+horizon+GRACE
            back = None
            if time.time() <= deadline:
                try:
                    back = await j.quote(r["mint"], USDC, int(r["qty"]))/1e6
                except (ValueError, httpx.HTTPError):
                    if time.time() <= deadline:
                        continue
            now = time.time()
            if now > deadline:
                back = None
            with db:
                db.execute("INSERT OR IGNORE INTO results VALUES(?,?,?,?,?,?,?)",
                           (r["mint"], horizon, now, back, net(back or 0),
                            sol/r["sol"]-1 if sol and back else None,
                            "quote" if back else "missing: stressed to zero"))


async def scan(db, j, picks=()):
    rows = [await j.token(m) for m in picks] if picks else await j.fetch("tokens/v2/toptrending/1h", limit=100)
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty trend list")
    source = "manual" if picks else "trending"
    count = 0
    for t in rows:
        if not isinstance(t, dict) or not t.get("id") or t["id"] in (USDC, WSOL):
            continue
        if db.execute("SELECT count(*) FROM entries WHERE ts>?", (time.time()-86400,)).fetchone()[0] >= 4:
            break
        if await enter(db, j, t, source):
            count += 1
        if count == 2 or j.due > time.monotonic()+5:
            break
    return count


def report(db):
    out = {"as_of_utc": stamp(time.time()), "unit":"USDC", "stake":STAKE,
           "research_only": True, "screened": db.execute("SELECT count(*) FROM observations").fetchone()[0],
           "decisions":dict(db.execute("SELECT decision,count(*) FROM observations GROUP BY decision")),
           "entries":[], "outcomes":[]}
    for row in db.execute("""SELECT e.ts,e.mint,symbol,source,verified,organic,cap,liquidity,price,back
                            FROM entries e JOIN observations USING(mint) ORDER BY e.ts"""):
        out["entries"].append(dict(row, utc=stamp(row["ts"]), immediate_net=round(net(row["back"]),4)))
    for h in HORIZONS:
        for src in ("trending","manual"):
            rows = db.execute("""SELECT r.* FROM results r JOIN observations USING(mint)
                                 WHERE horizon=? AND source=?""", (h, src)).fetchall()
            total = sum(e["source"]==src for e in out["entries"])
            if not total:
                continue
            pnl = [r["net"] for r in rows]
            observed = [r["net"] for r in rows if r["status"]=="quote"]
            paired = [r for r in rows if r["sol_return"] is not None]
            out["outcomes"].append(dict(source=src,minutes=h//60, pending=total-len(rows),
                quoted=sum(r["status"]=="quote" for r in rows), stressed_missing=sum(r["back"] is None for r in rows),
                observed_net=round(sum(observed),4) if observed else None,
                wins=sum(n>0 for n in pnl), net=round(sum(pnl),4) if pnl else None,
                without_best=round(sum(pnl)-max(0,max(pnl)),4) if pnl else None,
                beat_sol=sum(r["net"]/STAKE>r["sol_return"] for r in paired), compared=len(paired)))
    return out


async def main(args):
    if args.report:
        if not DB.exists():
            raise SystemExit("No study yet.")
        db = sqlite3.connect(DB.resolve().as_uri()+"?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        print(json.dumps(report(db), indent=2))
        return
    DB.parent.mkdir(exist_ok=True)
    db = sqlite3.connect(DB)
    init(db)
    stop = DB.with_suffix(".stop")
    started = time.monotonic()
    deadline = started + args.minutes*60
    next_scan = started
    async with httpx.AsyncClient(timeout=8) as http:
        async def get(host, url, **kw):
            return await http.get(url, **kw)
        j = Jupiter(get, key="")
        while not stop.exists():
            status = "ok"
            try:
                await settle(db, j)
                if time.monotonic()>=next_scan and (not args.minutes or time.monotonic()-started < 3600):
                    await scan(db,j,args.mint)
                    next_scan = time.monotonic()+300
            except (httpx.HTTPError, ValueError) as exc:
                status = type(exc).__name__
                next_scan = time.monotonic()+60
            with db:
                db.execute("INSERT INTO runs VALUES(?,?)", (time.time(),status))
            if args.output:
                from ctmc.scorecard import render
                tmp = args.output.with_suffix(".tmp")
                try:
                    tmp.write_text(render(db), encoding="utf8")
                    tmp.replace(args.output)
                except OSError as exc:
                    print("Scorecard update failed", type(exc).__name__, flush=True)
            print(stamp(time.time()), status, "entries", db.execute("SELECT count(*) FROM entries").fetchone()[0],
                  "results", db.execute("SELECT count(*) FROM results").fetchone()[0], flush=True)
            if time.monotonic()>=deadline:
                break
            await asyncio.sleep(min(20, max(0, deadline-time.monotonic())))
    print(json.dumps(report(db), indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=int, default=0, help="watch for N minutes; scan for the first hour")
    parser.add_argument("--mint", action="append", default=[], help="explicit research mint instead of trends")
    parser.add_argument("--output", type=Path, help="refresh a local HTML snapshot while watching")
    parser.add_argument("--report", action="store_true")
    asyncio.run(main(parser.parse_args()))
