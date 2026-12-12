"""Offline paper evidence dashboard. Optional current RugCheck annotations are time-stamped."""
import argparse
import asyncio
import sqlite3
import time
from html import escape
from pathlib import Path

import httpx

from ctmc.config import load, paper_config
from ctmc.forward import DB, HORIZONS, report, stamp
from ctmc.safety.checker import SafetyChecker


def money(n):
    return "Pending" if n is None else f"{n:+,.2f}"


async def audit(db):
    """Supplement observations only. Never modify eligibility or historical quotes."""
    cfg=paper_config(load())
    db.execute("""CREATE TABLE IF NOT EXISTS study_audit(
                mint TEXT PRIMARY KEY, ts REAL, result TEXT)""")
    async with httpx.AsyncClient(timeout=8) as client:
        checker = SafetyChecker(cfg["safety"], http=client)
        for mint, in db.execute("SELECT mint FROM entries WHERE mint NOT IN (SELECT mint FROM study_audit)"):
            try:
                rep=await checker.report(mint)
                if rep.get("mint") != mint:
                    continue
                verdict=checker.evaluate_solana(rep)
                result="Static checks passed only" if verdict.ok else "Blocked · "+", ".join(verdict.codes)
                with db:
                    db.execute("INSERT OR IGNORE INTO study_audit VALUES(?,?,?)",(mint,time.time(),result))
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                continue
            await asyncio.sleep(1)


def render(db):
    data=report(db)
    audits={}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='study_audit'").fetchone():
        audits={m:(stamp(ts),s) for m,ts,s in db.execute("SELECT mint,ts,result FROM study_audit")}
    by_key={(r["mint"],r["horizon"]):r for r in db.execute("SELECT * FROM results")}
    cards=[]
    for e in data["entries"]:
        m=e["mint"]
        checked, status=audits.get(m, ("","Not checked"))
        outcomes=[]
        for h in HORIZONS:
            r=by_key.get((m,h))
            if not r:
                outcomes.append("<td>—</td>")
            elif not r["back"]:
                outcomes.append("<td>Missing*</td>")
            else:
                age = r["ts"] - e["ts"]
                outcomes.append(f"<td>{money(r['net'])}<small>{age/60:.2f} min</small></td>")
        cards.append(f"""<tr><td><b>{escape(e['symbol'])}</b> · {escape(e['source'])}
          <small>{escape(m)}<br>{e['utc']} · Jupiter verified {'yes' if e['verified'] else 'unconfirmed'}</small></td>
          <td>${e['price']:.7g}<small>Cap ${e['cap']:,.0f}<br>Liquidity ${e['liquidity']:,.0f}</small></td>
          <td>{money(e['immediate_net'])}</td>{''.join(outcomes)}</tr>
          <tr><td colspan="6" class="audit">Static safety check · {escape(status)} {checked}</td></tr>""")
    lines=[]
    for o in data["outcomes"]:
        lines.append(f"""<tr><td>{o['source']} · {o['minutes']} min</td><td>{o['quoted']}</td>
            <td>{o['pending']}</td><td>{o['stressed_missing']}</td><td>{o['wins']}</td>
            <td><b>{money(o['observed_net'])}</b></td><td>{money(o['net'])}</td><td>{money(o['without_best'])}</td>
            <td>{o['beat_sol']} / {o['compared']}</td></tr>""")
    counts=" · ".join(f"{escape(k)} ({v})" for k,v in data["decisions"].items())
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>CTMC | Jupiter paper study</title>
    <style>
    body{{font:16px/1.55 system-ui;color:#182b36;background:#f5f7f7;margin:0}}
    main{{max-width:1140px;margin:auto;padding:4vw}} header{{background:#102b35;color:white;padding:26px;border-radius:16px}}
    h1{{font-size:clamp(26px,4vw,42px);letter-spacing:-.04em;line-height:1.1;margin:18px 0}}
    header strong{{font:700 13px monospace;color:#84f2c8;letter-spacing:1px}}
    h2{{margin:32px 0 12px;font-size:22px}} section{{overflow:auto;background:white;border:1px solid #d6dfdf;border-radius:12px}}
    table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;white-space:nowrap;text-align:right;font-size:14px}}
    td,th{{padding:13px;border-bottom:1px solid #e5eded}}th{{font-size:12px;background:#e5f0ed}}
    th:first-child,td:first-child{{text-align:left}}small{{display:block;color:#49616b;font-size:12px}}
    .audit{{font-size:13px;color:#73441c;background:#fff6ea}} p{{max-width:88ch}}
    </style><main><header><strong>CTMC &nbsp; / &nbsp; JUPITER &nbsp; / &nbsp; RESEARCH ONLY</strong>
    <h1>Can these picks cover their costs?</h1>
    {data['screened']} screened · {len(cards)} tracked · 40 USDC per scenario · {data['as_of_utc']}</header>
    <p>These are public market quotes. No wallet traded. This screen keeps rejected candidates visible.
    It measures a separate hypothesis from CTMC’s automated entries. A short sample cannot establish profitability.</p>
    <h2>Results after modeled costs · USDC</h2><section><table>
    <tr><th>Source / holding time</th><th>Quoted</th><th>Pending</th><th>Missing*</th><th>Wins</th>
    <th>Quoted net</th><th>Stress net*</th><th>Stress ex top win</th><th>Beat SOL</th></tr>{''.join(lines)}</table></section>
    <p>Each holding period reuses the same entries. Compare rows separately. SOL is the gross price change over the same window. The main research window is 24 hours.</p>
    <h2>Individual observations</h2><section><table><tr><th>Token / time in UTC</th>
    <th>Entry mark</th><th>Immediate</th><th>5 min</th><th>1 hour</th><th>24 hours</th></tr>{''.join(cards)}</table></section>
    <p>{counts}</p>
    <p>Entry mark is the USD reference price. Net estimates use the quoted raw token quantity and an independent sell quote, less 0.20 USDC per leg and 0.30% per leg for adverse movement. Actual fills may differ.</p>
    <p>— Pending or uncollected. * Missing exits after a three-minute grace period are excluded from quoted net. Only the stress columns assume zero proceeds on those exits. Static checks are dated separately. They do not certify safety or reconstruct launch conditions.</p>
    </main></html>"""


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--audit",action="store_true",help="Request a separate current RugCheck snapshot for new observations")
    p.add_argument("--output",type=Path,default=Path("data/jupiter-study.html"))
    args=p.parse_args()
    if not DB.exists():
        raise SystemExit("Run python -m ctmc.forward first.")
    db=sqlite3.connect(DB)
    db.row_factory=sqlite3.Row
    if args.audit:
        asyncio.run(audit(db))
    args.output.write_text(render(db),encoding="utf8")
    print(args.output.resolve())


if __name__=="__main__":
    main()
