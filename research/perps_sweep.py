"""Try candidate settings on the same prices: each is config.yaml with a few settings changed, run through the
live code on the base book alone, and shown beside the shipped settings, after all costs.

Pick on one period and confirm the pick on another (the two spans of --spans); a setting that only wins on the
span it was picked on is luck.

    python research/perps_sweep.py --data ~/ctmc-history --spans 2026-08-01:2026-10-01,2026-10-01:2026-12-01 \
        --candidates research/candidates.yaml --out out [--jobs 4]
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ctmc.perps.backtest import Backtester, load_data  # noqa: E402
from ctmc.perps.config import merge, perps_section_config  # noqa: E402

KEEP = ("trades", "win_rate", "net", "gross", "fees", "expectancy_r", "expectancy_r_ci", "avg_win", "avg_loss",
        "profit_factor", "max_drawdown", "avg_hold_h", "cost_r", "post_exit_mfe_r", "liquidations", "by_reason",
        "by_symbol", "by_side", "by_kind")


def epoch(day: str) -> float:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()


def one(job: tuple) -> dict:
    data_dir, span, name, section, symbols = job
    t0 = time.monotonic()
    start, end = (epoch(d) for d in span.split(":"))
    pcfg = dict(perps_section_config(section))
    pcfg["symbols"] = symbols or pcfg["symbols"]
    data = load_data(Path(data_dir), pcfg["symbols"], start, end, int(pcfg["backtest"]["warmup_days"]))
    s = Backtester(pcfg, data, books=["base"]).run().summary["base"]
    return {"span": span, "name": name, "seconds": round(time.monotonic() - t0),
            **{k: s.get(k) for k in KEEP}}


def table(rows: list[dict]) -> str:
    out = []
    for span in dict.fromkeys(r["span"] for r in rows):
        out += ["", f"## {span.replace(':', ' to ')}", "",
                f"{'settings':<22}{'trades':>7}{'win%':>7}{'R/trade':>9}{'95% range':>17}{'net $':>9}{'before costs':>14}"
                f"{'cost R':>8}{'avg win':>9}{'avg loss':>10}{'hold h':>8}{'max dd':>8}"]
        for r in (r for r in rows if r["span"] == span):
            if not r["trades"]:
                out.append(f"{r['name']:<22}{0:>7}")
                continue
            lo, hi = r["expectancy_r_ci"] or (float("nan"),) * 2
            f = lambda v, spec: "n/a" if v is None else format(v, spec)          # noqa: E731
            out.append(f"{r['name']:<22}{r['trades']:>7}{f(r['win_rate'], '.1%'):>7}{f(r['expectancy_r'], '+.3f'):>9}"
                       f"{f'{lo:+.2f} to {hi:+.2f}':>17}{f(r['net'], '+,.0f'):>9}{f(r['gross'], '+,.0f'):>14}"
                       f"{f(r['cost_r'], '.3f'):>8}{f(r['avg_win'], '+.1f'):>9}{f(r['avg_loss'], '+.1f'):>10}"
                       f"{f(r['avg_hold_h'], '.1f'):>8}{f(r['max_drawdown'], ',.0f'):>8}")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", required=True)
    ap.add_argument("--spans", required=True)
    ap.add_argument("--candidates", required=True)
    ap.add_argument("--symbols", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--jobs", type=int, default=0)
    a = ap.parse_args()
    base = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))["perps"]
    picks = yaml.safe_load(Path(a.candidates).read_text(encoding="utf-8"))
    symbols = [s for s in a.symbols.split(",") if s]
    jobs = [(a.data, span, name, merge(base, over or {}), symbols) for span in a.spans.split(",")
            for name, over in picks.items()]
    for job in jobs:
        perps_section_config(job[3])                # a typo stops the run now, not an hour in
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    with mp.get_context("spawn").Pool(a.jobs or mp.cpu_count(), maxtasksperchild=1) as pool:
        for row in pool.imap(one, jobs, chunksize=1):
            rows.append(row)
            print(f"{row['span']} {row['name']}: {row['trades']} trades, {row['expectancy_r']} R, "
                  f"{row['seconds']} s", file=sys.stderr, flush=True)
            (out / "sweep.json").write_text(json.dumps(rows, indent=1, default=str), encoding="utf-8")
            (out / "sweep.txt").write_text(table(rows) + "\n", encoding="utf-8")
    print(table(rows))


if __name__ == "__main__":
    main()
