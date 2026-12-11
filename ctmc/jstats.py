"""Statistics over the candidate journal, and the `ctmc journal` command.

The journal (ctmc/candidates.py) holds every coin a lane looked at; the outcome tracker
(ctmc/outcomes.py) notes what the price did afterwards. This module only reads: it turns those
rows into three tables. It makes no network call and writes nothing.

  population    the first sighting per (lane, coin). Later looks at the same coin are context,
                not evidence, and are left out of every table.
  incomplete    a first sighting whose price record cannot be trusted as a whole: never followed
                (no price at the look, or the tracker has not looked yet), marks that came late
                (gappy), or a mark from a doubtful pool (suspect). Such rows are counted and
                shown, and they are never a win, never a death and never part of an average.
  lane table    per lane: how many coins it saw, and of the complete ones how many were fully
                checked, would have been bought, died within 24 h, reached 2x and 10x - plus
                what the configured exits would have banked on the finished would-buy rows.
  gate table    per gate, over fully checked coins: how many it refused, how many it refused
                alone, and of those how many ran 3x and how many died within 24 h. Both columns
                together are the gate's cost and its use.
  missed        skipped coins that ran afterwards, with the gates that refused them - and, for
                every gate that did so alone, how many coins the same gate kept out that died.

Every figure comes from sample prices, not fills, so it flatters a real order.
"""
from __future__ import annotations

import json
import sqlite3
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path

from rich.cells import cell_len

from ctmc.candidates import GATES, WOULD_BUY, CandidateJournal, day_of
from ctmc.config import DEFAULTS

DAY_S = 86400.0
WEEK_S = 7 * DAY_S
RAN_MULT = 3.0                    # a refused coin "ran" from this multiple on (gate table; default of `missed`)
DEFAULT_DAYS = 30                 # how far back the tables look when --days is not given
SIM_LABEL = "sample fills: optimistic"
POPULATION = ("POPULATION: first sighting per (lane, mint).",
              "Incomplete rows are shown, never averaged, never dropped.")
# lanes are listed in the order the config names them; lanes it does not know follow by name
LANE_ORDER = tuple(name for name, sec in DEFAULTS["lanes"].items() if isinstance(sec, dict) and "mode" in sec)
WEEK_MARKS = ("m_1h", "m_6h", "m_24h", "m_7d")          # the price marks kept from a row's first week
DECISION_WORDS = {"buy": "bought", "shadow": "would have bought", "skip": "skipped"}
WIDTH = 78                        # every printed line fits a narrow terminal
HEAD, DIM = "bold bright_cyan", "grey62"
MINT_ROWS = ("SELECT c.*, o.* FROM candidates c LEFT JOIN outcomes o ON o.cand_id = c.id "
             "WHERE c.mint = ? AND c.ts >= ? ORDER BY c.ts, c.id")


# ── the tables (pure: rows in, plain data out) ───────────────

def population(rows) -> list:
    """The rows statistics may count: the first sighting per (lane, coin)."""
    return [r for r in rows if r["is_first"] == 1]


def incomplete(row) -> bool:
    """True when the row's price record cannot be trusted as a whole: it is not followed (no
    price at the look), the tracker has not looked at it yet, a mark came late (gappy) or a mark
    came from a doubtful pool (suspect)."""
    return row["cand_id"] is None or row["last_ts"] is None or bool(row["gappy"]) or bool(row["suspect"])


def _failed(row) -> list[str]:
    """The gates a row failed, in the order they ran."""
    raw = row["failed"]
    try:
        codes = json.loads(raw) if isinstance(raw, str) else list(raw or [])
    except (TypeError, ValueError):
        codes = []
    codes = [c for c in dict.fromkeys(codes) if isinstance(c, str) and c] if isinstance(codes, list) else []
    return codes or ([row["gate"]] if row["gate"] else [])


def _dead_24h(row) -> bool:
    return row["t_dead"] is not None and row["t_dead"] <= DAY_S


def _reached(row, mult: float) -> bool:
    return row["max_mult"] is not None and row["max_mult"] >= mult


def _share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _lane_key(lane: str) -> tuple:
    return (LANE_ORDER.index(lane), "") if lane in LANE_ORDER else (len(LANE_ORDER), lane)


def lane_table(rows) -> list[dict]:
    """Base rates per lane, over first sightings only.

    `seen` counts every first sighting and `incomplete` / `incomplete_share` those whose price
    record cannot be trusted. Every other figure is about the complete rows alone: `vetted` and
    `would_buy` are counts; `dead24h`, `ge2x` and `ge10x` are shares of the complete rows (None
    when there is none). `sim_n`, `sim_mean` and `sim_ex_best` are the configured exits replayed
    over the finished would-buy rows: how many, their mean banked multiple, and the mean without
    the single best one (None when nothing is left).
    """
    lanes: dict[str, list] = {}
    for r in population(rows):
        lanes.setdefault(r["lane"], []).append(r)
    out = []
    for lane in sorted(lanes, key=_lane_key):
        seen = lanes[lane]
        full = [r for r in seen if not incomplete(r)]
        sims = sorted(r["sim_base"] for r in full if r["decision"] in WOULD_BUY and r["sim_base"] is not None)
        out.append({
            "lane": lane, "seen": len(seen), "complete": len(full), "incomplete": len(seen) - len(full),
            "incomplete_share": (len(seen) - len(full)) / len(seen),
            "vetted": sum(1 for r in full if r["vetted"]),
            "would_buy": sum(1 for r in full if r["decision"] in WOULD_BUY),
            "dead24h": _share(sum(1 for r in full if _dead_24h(r)), len(full)),
            "ge2x": _share(sum(1 for r in full if _reached(r, 2)), len(full)),
            "ge10x": _share(sum(1 for r in full if _reached(r, 10)), len(full)),
            "sim_n": len(sims), "sim_mean": _mean(sims), "sim_ex_best": _mean(sims[:-1]), "sim_label": SIM_LABEL,
        })
    return out


def gate_table(rows) -> list[dict]:
    """What each gate did, over fully checked first sightings.

    `blocked`: coins that failed the gate (a coin failing two gates counts for both).
    `only_this`: coins that failed this gate and no other. Of those, `only_ge3x` later reached
    3x and `only_dead24h` died within 24 h (complete rows only), and `only_incomplete` have a
    price record that cannot be trusted and count on neither side.
    """
    table: dict[str, dict] = {}
    for r in population(rows):
        if not r["vetted"]:
            continue
        failed = _failed(r)
        for code in failed:
            table.setdefault(code, {"gate": code, "blocked": 0, "only_this": 0, "only_ge3x": 0,
                                    "only_dead24h": 0, "only_incomplete": 0})["blocked"] += 1
        if len(failed) == 1:
            g = table[failed[0]]
            g["only_this"] += 1
            if incomplete(r):
                g["only_incomplete"] += 1
            else:
                g["only_ge3x"] += _reached(r, RAN_MULT)
                g["only_dead24h"] += _dead_24h(r)
    order = list(GATES)
    return sorted(table.values(), key=lambda g: (order.index(g["gate"]) if g["gate"] in GATES else len(order), g["gate"]))


def _plain(text) -> str:
    """Text that came from outside (a coin's symbol, a reason) as one clean line: nothing that
    could break a table or steer the terminal."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in str(text or "")).split())


def _view(row) -> dict:
    """One journal row as the reports show it.

    `max_mult` is the highest multiple seen while the row was followed. `max_7d` is the highest
    of its first seven days; when the high came later, only the marks kept from that week are
    known and `max_7d_floor` says the true figure is at least that.
    """
    failed, top = _failed(row), row["max_mult"]
    week, floor = top, False
    if top is not None and row["max_ts"] is not None and row["max_ts"] - row["ts"] > WEEK_S:
        week, floor = min(top, max([1.0] + [row[k] for k in WEEK_MARKS if row[k] is not None])), True
    return {
        "mint": row["mint"], "symbol": _plain(row["symbol"]), "lane": row["lane"], "ts": row["ts"], "seen": row["day"],
        "decision": row["decision"], "first": row["is_first"] == 1, "vetted": bool(row["vetted"]),
        "gates": failed, "sole": bool(row["vetted"]) and len(failed) == 1, "reason": _plain(row["reason"]),
        "max_mult": top, "max_7d": week, "max_7d_floor": floor, "dead24h": _dead_24h(row),
        "followed": row["cand_id"] is not None, "looked": row["last_ts"] is not None, "incomplete": incomplete(row),
    }


def _coins(n: int) -> str:
    return f"{n:,} coin{'' if n == 1 else 's'}"


def missed(rows, min_mult: float = RAN_MULT) -> tuple[list[dict], list[str]]:
    """Skipped first sightings whose price later reached `min_mult` times the entry, and the
    counterweight: for every gate that stopped a listed coin on its own, how many coins the same
    gate also stopped that died within 24 h.

    Returns (rows, lines). Rows with a trustworthy price record come first, the biggest runner on
    top; rows flagged `incomplete` follow and are in no count. `sole` is True when the coin was
    fully checked and one gate alone refused it. A coin that was never fully checked gets its
    own kind of line: how many others stopped at the same point died.
    """
    pop = population(rows)
    found = [_view(r) for r in pop if r["decision"] == "skip" and _reached(r, min_mult)]
    found.sort(key=lambda v: (v["incomplete"], -v["max_mult"], v["ts"]))
    by_gate = {g["gate"]: g for g in gate_table(rows)}
    lines: list[str] = []
    for v in found:
        if len(v["gates"]) != 1:
            continue
        code = v["gates"][0]
        if v["vetted"]:
            line = f"{code} also sole-blocked {_coins(by_gate[code]['only_dead24h'])} that died within 24 h."
        else:
            n = sum(1 for r in pop if not r["vetted"] and _failed(r) == [code] and not incomplete(r) and _dead_24h(r))
            line = f"{code} also left {_coins(n)} unchecked that died within 24 h."
        if line not in lines:
            lines.append(line)
    return found, lines


# ── words and layout for the owner ───────────────────────────

def _say(con, text: str = "", style: str | None = None) -> None:
    """One line exactly as written: no markup, no colouring of numbers, no re-wrapping."""
    con.print(text, style=style, markup=False, emoji=False, highlight=False, soft_wrap=True)


def _wrap(text: str, width: int) -> list[str]:
    """Text cut into lines at spaces only: a gate name or a word like `would-buy` stays whole."""
    return textwrap.wrap(text, width, break_long_words=False, break_on_hyphens=False) or [""]


def _para(con, text: str, style: str | None = None, indent: str = "") -> None:
    """Running text, wrapped by hand so that no line is wider than a narrow terminal."""
    for line in _wrap(text, WIDTH - len(indent)):
        _say(con, indent + line, style)


def _widths(head: list[str], body: list[list[str]]) -> list[int]:
    """Column widths in screen cells (a symbol in wide characters takes two cells per character)."""
    return [max(cell_len(cell) for cell in column) for column in zip(head, *body)]


def _grid(head: list[str], body: list[list[str]], left: int = 1) -> list[str]:
    """Aligned text lines, the header first: the first `left` columns flush left, the rest right."""
    widths = _widths(head, body)
    return ["  ".join(cell + " " * (w - cell_len(cell)) if i < left else " " * (w - cell_len(cell)) + cell
                      for i, (cell, w) in enumerate(zip(cells, widths))).rstrip() for cells in [head, *body]]


def _show(con, lines: list[str]) -> None:
    for i, line in enumerate(lines):
        _say(con, line, None if i else "bold")


def _population(con) -> None:
    _say(con)
    for line in POPULATION:
        _say(con, line, HEAD)


def _pct(share: float | None) -> str:
    if share is None:
        return "-"
    pct = share * 100
    if pct == 0 or pct >= 1:
        return f"{pct:.0f}%"
    return "<0.1%" if pct < 0.1 else f"{pct:.1f}%"


def _x(mult: float | None, digits: int = 1) -> str:
    return "-" if mult is None else f"{mult:,.0f}" if mult >= 1000 else f"{mult:.{digits}f}"


def _peaks(v: dict) -> str:
    """`6.1 / 6.1`: the highest multiple in the first 7 days / in 30 days ('?' = not reliable)."""
    if v["max_mult"] is None:
        return "-"
    return f"{'>=' if v['max_7d_floor'] else ''}{_x(v['max_7d'])} / {_x(v['max_mult'])}{' ?' if v['incomplete'] else ''}"


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _gate_names(con, codes) -> None:
    known = [c for c in dict.fromkeys(codes) if c in GATES]
    if known:
        _say(con, "  what the gate names mean", DIM)
        width = max(map(len, known))
        for code in known:
            _say(con, f"    {code:<{width}}  {GATES[code]}", DIM)


def _print_tables(con, rows) -> None:
    lanes, gates = lane_table(rows), gate_table(rows)
    _population(con)
    _show(con, _grid(["lane", "seen", "vetted", "would-buy", "incomplete", "dead24h", ">=2x", ">=10x"],
                     [[t["lane"], f"{t['seen']:,}", f"{t['vetted']:,}", f"{t['would_buy']:,}",
                       _pct(t["incomplete_share"]), _pct(t["dead24h"]), _pct(t["ge2x"]), _pct(t["ge10x"])] for t in lanes]))
    _show(con, _grid(["lane", "finished", "exits banked", "without best", ""],
                     [[t["lane"], f"{t['sim_n']:,}", *("-" if m is None else _x(m, 2) + "x" for m in (t["sim_mean"], t["sim_ex_best"])),
                       f"[{t['sim_label']}]"] for t in lanes]))
    _para(con, "seen = every first sighting. Every other column counts complete rows only: coins whose price was "
               "followed without gaps, from a pool that can be trusted. A coin that turned up today can still die "
               "or run.", DIM, "  ")
    _para(con, "finished = would-buy coins that died or were followed to the end. exits banked = what the bot's own "
               "exit rules would have banked on their prices, on average (1.00x = money back). without best = the "
               "same without the single best coin. Dead coins finish first, so a young record reads low.", DIM, "  ")
    if not gates:
        _say(con)
        _say(con, "No fully checked coin failed a gate in this period: there is no gate table.")
        return
    _population(con)
    grid = _grid(["gate", "blocked", "only-this", ">=3x", "dead in 24h", "incomplete"],
                 [[g["gate"], *(f"{g[k]:,}" for k in ("blocked", "only_this", "only_ge3x", "only_dead24h", "only_incomplete"))]
                  for g in gates])
    _say(con, " " * grid[0].index(">=3x") + "of the only-this coins:", "bold")
    _show(con, grid)
    _para(con, "blocked = fully checked coins the gate refused (a coin can fail several gates). only-this = coins "
               "that failed this gate and no other. Of those: how many later reached 3x, how many died within 24 h, "
               "and how many have an incomplete price record and count on neither side.", DIM, "  ")
    _gate_names(con, [g["gate"] for g in gates])


def _print_missed(con, rows, min_mult: float, scope: str) -> None:
    found, lines = missed(rows, min_mult)
    if not found:
        _say(con)
        _say(con, f"No skipped coin reached {min_mult:g}x {scope}.")
        return
    head = ["symbol", "lane", "seen", "max x 7d/30d"]
    need = max(len(code) + 1 for v in found for code in v["gates"] or ["-"])       # one gate name and its comma
    for cap in range(12, 5, -1):                                # long symbols give way until a gate name fits
        cells = [[(v["symbol"] or v["mint"])[:cap].rstrip(), v["lane"][:9], v["seen"], _peaks(v)] for v in found]
        room = WIDTH - sum(_widths(head, cells)) - 2 * len(head) - len("  sole?")
        if room >= need:
            break
    body = []
    for row, v in zip(cells, found):
        gates = _wrap(", ".join(v["gates"]) or "-", max(room, need))
        body.append([*row, gates[0], "yes" if v["sole"] else "no" if v["vetted"] else "-"])
        body += [["", "", "", "", more, ""] for more in gates[1:]]
    _population(con)
    _show(con, _grid([*head, "failing gates", "sole?"], body, len(head) + 2))
    _say(con)
    for line in lines:
        _say(con, line)
    _para(con, "max x = the highest price after the look, as a multiple of the price at the look: in the first 7 "
               "days / in 30 days. '>=' = the high came after day 7. sole? yes = one gate alone refused the coin; "
               "'-' = the coin was never fully checked. '?' = gaps in the price record or a doubtful pool: not a "
               "reliable figure, and in no count.", DIM, "  ")
    _gate_names(con, [code for v in found for code in v["gates"]])


def _print_mint(con, rows, mint: str, scope: str) -> None:
    views = [_view(r) for r in rows]
    symbol = next((v["symbol"] for v in views if v["symbol"]), "")
    _say(con, f"{symbol} · {mint}" if symbol else mint, "bold")
    _say(con, f"{len(views):,} row{'' if len(views) == 1 else 's'} {scope}, oldest first")
    _population(con)

    def field(name: str, text: str) -> None:
        for n, line in enumerate(_wrap(text, WIDTH - 17)):
            _say(con, f"    {name if n == 0 else '':<13}{line}")

    for v in views:
        _say(con, f"{_when(v['ts'])} UTC · {v['lane']} · {DECISION_WORDS.get(v['decision'], v['decision'])}"
                  + (" · first sighting" if v["first"] else ""), "bold")
        if v["decision"] == "skip":
            note = " (the only failing gate)" if v["sole"] else "" if v["vetted"] else " (never fully checked)"
            field("stopped by", (", ".join(v["gates"]) or "-") + note)
        if v["reason"]:
            field("reason", v["reason"])
        if not v["followed"]:
            field("since then", "not followed: " + ("no price at that moment" if v["first"] or v["decision"] == "buy"
                                                    else "only first sightings and buys are"))
            continue
        if not v["looked"]:
            field("since then", "followed, no price mark yet")
            continue
        field("since then", f"highest {'at least ' if v['max_7d_floor'] else ''}{_x(v['max_7d'])}x in the first 7 days, "
                            f"{_x(v['max_mult'])}x in 30 days")
        if v["dead24h"]:
            field("", "died within 24 h")
        if v["incomplete"]:
            field("", "price record incomplete: not a reliable figure")
    _gate_names(con, [code for v in views for code in v["gates"]])


def _overflow(cj, since: float, now: float) -> int:
    """First sightings above the daily limit in the period: counted by the journal, never written."""
    total = 0
    for (value,) in cj.db.execute("SELECT value FROM jkv WHERE key >= ? AND key <= ?",
                                  (f"overflow:{day_of(max(since, 0.0))}", f"overflow:{day_of(now)}")):
        try:
            total += int(value if isinstance(value, (int, float)) else json.loads(value))
        except (TypeError, ValueError):
            continue
    return total


def _stop(con, text: str, cause: Exception | None = None) -> None:
    _say(con, f"journal: {text}", "bold red")
    raise SystemExit(1) from cause


def cmd_journal(cfg, args, con) -> None:
    """python -m ctmc journal [missed] [--days N] [--lane L] [--min-mult X] [--mint M] [--live].

    Reads the candidate journal of the chosen mode. No network, and nothing is written: a
    journal that does not exist yet is not created.
    """
    live = bool(getattr(args, "live", False))
    days, lane, mint = getattr(args, "days", None), getattr(args, "lane", None), getattr(args, "mint", None)
    wants_missed = getattr(args, "view", None) == "missed"
    min_mult = getattr(args, "min_mult", None)
    min_mult = RAN_MULT if min_mult is None else min_mult
    file = Path("data") / f"{'live' if live else 'paper'}-candidates.sqlite"
    _say(con, f"CANDIDATE JOURNAL · {'real money' if live else 'paper money'} · {file}", HEAD)
    if days is not None and days < 1:
        _stop(con, "--days must be 1 or more.")
    if not min_mult > 0:
        _stop(con, "--min-mult must be above 0.")
    now = time.time()
    span = days or (None if mint else DEFAULT_DAYS)                  # one coin: its whole record unless --days says so
    since = now - span * DAY_S if span else 0.0
    scope = f"in the last {span:,} day{'' if span == 1 else 's'}" if span else "on record"
    cj = None
    try:
        if file.exists():
            cj = CandidateJournal(file, cfg)
            cj.db.execute("PRAGMA query_only = ON")                  # from here on this connection cannot write
        if cj is None or cj.db.execute("SELECT 1 FROM candidates LIMIT 1").fetchone() is None:
            _say(con, "no candidates yet")
            if mint:
                _say(con, f"{mint}: never a candidate")
            return
        if mint:
            rows = list(cj.db.execute(MINT_ROWS, (mint, since)))
            if rows:
                _print_mint(con, rows, mint, scope)
            else:
                _say(con, f"{mint}: never a candidate" + (f" {scope}" if span else ""))
        else:
            rows = cj.rows(lane, since)
            first = len(population(rows))
            if wants_missed:
                _say(con, f"MISSED: skipped coins that later reached {min_mult:g}x or more", "bold")
            _say(con, f"first seen {scope} · {first:,} first sighting{'' if first == 1 else 's'}"
                      + (f" · lane {lane}" if lane else ""))
            if not first:
                _say(con)
                _say(con, f"no candidates {scope}" + (f" for lane {lane}" if lane else ""))
            elif wants_missed:
                _print_missed(con, rows, min_mult, scope)
            else:
                _print_tables(con, rows)
        over = _overflow(cj, since, now)
        if over:
            _say(con)
            _para(con, f"OVERFLOW: {over:,} first sighting{'' if over == 1 else 's'} {scope} came after the daily limit "
                       f"of {int(cj.j['max_new_per_day']):,} rows. They were counted, not recorded"
                       + (": this coin may have been among them." if mint
                          else ", and are in no figure above (all lanes together)."), "yellow")
    except sqlite3.Error as exc:
        _stop(con, f"the file could not be read ({exc.__class__.__name__}: {exc}).", exc)
    finally:
        if cj is not None:
            cj.close()
