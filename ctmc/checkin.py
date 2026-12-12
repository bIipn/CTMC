"""Private paper status. Local preview by default. --send requires an owner-only Telegram setup."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import time

import httpx

from ctmc.candidates import GATES
from ctmc.config import load
from ctmc.__main__ import _load_dotenv
from ctmc.forward import report


def read(path):
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    return closing(db)


def message(root, now, title):
    since = now-3600
    lines = [f"CTMC | PAPER | {title}",
             datetime.fromtimestamp(now, timezone.utc).strftime("%b %d · %H:%M UTC")]
    healthy = False
    try:
        with read(root/"paper.sqlite") as db:
            row = db.execute("SELECT value FROM kv WHERE key='paper_health'").fetchone()
            h = json.loads(row[0]) if row else {}
            age = round(now-h["ts"])
            healthy = h.get("paper") is True and 0 <= age <= 45
            state = "Running" if healthy else "OFFLINE or stale — last snapshot"
            gate = "paused" if h["halt"] else "market guard blocked" if h["guard"] else "enabled"
            lines += [f"{state} · heartbeat {age}s ago", f"Entries {gate} at snapshot · {h['queue']} queued",
                      "Last prices at snapshot · " + ", ".join(f"{k} {v}s" if v is not None else f"{k} missing"
                                                               for k,v in h["leaders_age_s"].items()),
                      f"Cash ${h['cash']:,.2f} · open positions {h['open']}"]
            buys,sells = [db.execute("SELECT count(*) FROM fills WHERE status='confirmed' AND side=? AND ts>=?",
                                     (side,since)).fetchone()[0] for side in ("buy","sell")]
            rows = db.execute("""SELECT pnl_usd,fees_usd FROM positions WHERE status='closed' AND closed_at>=?
                UNION ALL SELECT pnl_usd,fees_usd FROM archived_positions WHERE closed_at>=?""",(since,since)).fetchall()
            net = sum(r["pnl_usd"] for r in rows)
            fees = sum(r["fees_usd"] or 0 for r in rows)
            lines += ["", f"Last hour · {buys} buys · {sells} sales · {len(rows)} closed",
                      f"Closed net ${net:+,.2f} · ${fees:,.2f} network fees included" if rows else "No closed result yet this hour"]
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        lines.append("Runner status unavailable. Check the paper process.")
        healthy = False
    try:
        with read(root/"paper-candidates.sqlite") as db:
            rows = db.execute("SELECT lane,decision,gate,reason FROM candidates WHERE ts>=?",(since,)).fetchall()
            skips = Counter()
            for r in rows:
                if r["decision"] == "skip":
                    code = r["gate"]
                    if code == "clusters.linked" and "funding history incomplete" in r["reason"]:
                        code = "clusters.unknown"
                    if code == "jupiter.audit" and "missing fresh" in r["reason"]:
                        code = "market.price"
                    skips[GATES.get(code, code or "other")] += 1
            lines.append(f"{len(rows)} candidate records · {sum(skips.values())} skips")
            lines.extend(f"• {n} {reason}" for reason,n in skips.most_common(3))
            leaders = load()["leaders"]
            for name in ("WIF","FARTCOIN"):
                r = db.execute("""SELECT decision,gate,ts FROM candidates WHERE lane='established'
                    AND mint=? ORDER BY ts DESC LIMIT 1""",(leaders.get(name),)).fetchone()
                if r:
                    lines.append(f"{name} · {r['decision']} {GATES.get(r['gate'], r['gate'])} ({int((now-r['ts'])/60)}m ago)")
    except sqlite3.Error:
        lines.append("Candidate journal unavailable")
    complete = False
    try:
        with read(root/"jupiter-study.sqlite") as db:
            data = report(db)
            last = db.execute("SELECT max(ts) FROM runs").fetchone()[0]
            outcomes = [o for o in data["outcomes"] if o["minutes"] == 1440]
            complete = bool(outcomes) and not any(o["pending"] for o in outcomes)
            state = "24h complete" if complete else "collecting" if last and now-last < 120 else "stale"
            lines += ["", f"Separate Jupiter study · {state}"]
            for o in data["outcomes"]:
                net = o["observed_net"]
                result = f"{net:+.2f} USDC" if net is not None else "no quotes yet"
                lines.append(f"{o['source']} {o['minutes']}m · {result} · {o['pending']} pending · {o['stressed_missing']} missing")
    except sqlite3.Error:
        lines.append("Jupiter research unavailable")
    lines += ["", "No real orders · X and smart-wallet signals off"]
    return "\n".join(lines), healthy, complete


def deliver(text, client):
    token = os.environ.get("TELEGRAM_BOT_TOKEN","")
    owner = os.environ.get("TELEGRAM_OWNER_ID","")
    if not token or not owner.isdigit() or owner != os.environ.get("TELEGRAM_CHAT_ID"):
        raise ValueError("owner not configured")
    base = "https://api.telegram.org/bot"+token+"/"
    r = client.post(base+"getChat", json={"chat_id":owner})
    r.raise_for_status()
    chat = r.json()["result"]
    if chat["type"]!="private" or str(chat["id"])!=owner:
        raise ValueError("private owner required")
    r = client.post(base+"sendMessage",json={"chat_id":owner,"text":text,"disable_web_page_preview":True})
    r.raise_for_status()
    reply = r.json()
    if not reply.get("ok") or str(reply["result"]["chat"]["id"])!=owner:
        raise ValueError("delivery unconfirmed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send",action="store_true")
    parser.add_argument("--startup",action="store_true")
    args=parser.parse_args()
    _load_dotenv()
    now=time.time()
    text,healthy,complete=message(Path("data"),now,"Startup" if args.startup else "Hourly check")
    print(text)
    if args.send:
        with sqlite3.connect("data/checkins.sqlite",timeout=4) as db:
            db.execute("CREATE TABLE IF NOT EXISTS sent(ts REAL, healthy INTEGER, complete INTEGER)")
            db.execute("BEGIN IMMEDIATE")
            last=db.execute("SELECT ts,healthy,complete FROM sent ORDER BY ts DESC LIMIT 1").fetchone()
            if last and now-last[0]<2700 and (healthy,complete)==last[1:]:
                print("Duplicate suppressed")
                return
            try:
                with httpx.Client(timeout=12,follow_redirects=False) as client:
                    deliver(text,client)
            except Exception as e:
                raise SystemExit("Telegram delivery failed: "+type(e).__name__) from None
            db.execute("INSERT INTO sent VALUES(?,?,?)",(now,healthy,complete))
            print("Telegram private delivery confirmed")


if __name__=="__main__":
    main()
