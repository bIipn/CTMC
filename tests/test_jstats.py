"""Statistics over the candidate journal, and the `ctmc journal` command.

All offline. Every row is written through the real journal (`record`) and the interface the
outcome tracker uses (`save_marks`), so the tables are read from the row shape the bot produces.
Coins are made-up names ("MintA"), and every price and figure is invented.
"""
from __future__ import annotations

import inspect
import re
import socket
import time
from pathlib import Path

import pytest
from rich.cells import cell_len

from ctmc import config, jstats
from ctmc.__main__ import main
from ctmc.candidates import GATES, Candidate, CandidateJournal, GateVector
from ctmc.jstats import gate_table, incomplete, lane_table, missed, population

ROOT = Path(__file__).parents[1]
CFG = config.load(ROOT / "config.yaml")
NOW = time.time()                          # the command looks back from the real clock, so rows are dated before it
HOUR, DAY = 3600.0, 86400.0
MCAP, LP, TOP10 = "universe.mcap_liq", "safety.lp_locked", "safety.top10"


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Book:
    """Writes journal rows the way the bot does: the look through `record`, and what the
    tracker would have noted afterwards through `save_marks`.

    `top` = the highest multiple it reached, `top_after` seconds after the look; `dead` = it died
    that many seconds after the look; `sim` = it is finished and the replayed exits banked this
    multiple; `looked=False` = the tracker has not looked at it yet. Anything else is an outcome
    column as it is stored (gappy, suspect, m_7d, ...).
    """

    def __init__(self, cj: CandidateJournal, clock: Clock) -> None:
        self.cj, self.clock = cj, clock

    def __call__(self, mint, lane="trend", decision="skip", gates=(), vetted=True, price=1.0, reason="", symbol=None,
                 looked=True, top=None, top_after=HOUR, dead=None, sim=None, **outcome) -> int:
        vector = GateVector()
        for code in gates:
            vector.fail(code)
        cid = self.cj.record(Candidate(mint=mint, lane=lane, decision=decision, gates=vector, vetted=vetted,
                                       price=price, trip=0.0, reason=reason,
                                       symbol=mint[4:] if symbol is None else symbol))
        assert cid is not None, "the journal merged or dropped a row this test meant to write"
        fields = dict(outcome)
        if looked:
            fields.update(last_ts=self.clock.t + 30, n_samples=1)
        if top is not None:
            fields.update(max_mult=top, max_ts=self.clock.t + top_after)
        if dead is not None:
            fields.update(t_dead=dead, status="dead")
        if sim is not None:
            fields.update(sim_base=sim, status=fields.get("status", "done"))
        self.cj.save_marks([(cid, fields)], [])
        return cid


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("journal statistics must not open a connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)


@pytest.fixture
def book(tmp_path, monkeypatch):
    """The paper journal of a fresh folder (the one `python -m ctmc journal` reads there), a
    clock set two days back, and the writer."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "80")
    clock = Clock(NOW - 2 * DAY)
    cj = CandidateJournal(tmp_path / "data" / "paper-candidates.sqlite", CFG, clock)
    return cj, clock, Book(cj, clock)


@pytest.fixture
def cli(capsys):
    def run(*args, code=None) -> str:
        argv = ["--config", str(ROOT / "config.yaml"), *args]
        if code is None:
            main(argv)
        else:
            with pytest.raises(SystemExit) as stop:
                main(argv)
            assert stop.value.code == code
        return capsys.readouterr().out
    return run


def line_with(out: str, *words: str) -> str:
    """The one printed line that holds every word."""
    found = [l for l in out.splitlines() if all(w in l for w in words)]
    assert len(found) == 1, f"{len(found)} lines hold {words}:\n{out}"
    return found[0]


def table_after(out: str, n: int) -> list[str]:
    """The lines that follow the n-th POPULATION header (two lines long), up to the next blank line."""
    lines = out.splitlines()
    heads = [i for i, l in enumerate(lines) if l == jstats.POPULATION[0]]
    assert lines[heads[n] + 1] == jstats.POPULATION[1] and lines[heads[n] - 1] == ""
    rest = lines[heads[n] + 2:]
    return rest[:rest.index("")] if "" in rest else rest


def coins(table: list[str]) -> list[str]:
    """The symbols of a printed coin table, top to bottom (a long row continues on indented lines)."""
    return [l.split()[0] for l in table[1:] if not l.startswith(" ")]


def everything(cj) -> list:
    """Every stored row of every table, to prove that nothing was written."""
    return [tuple(r) for table in ("candidates", "outcomes", "cand_path", "jkv")
            for r in cj.db.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]


# ── the tables ───────────────────────────────────────────────

def test_lane_table_population_and_incomplete_rows(book):
    cj, clock, add = book
    # complete rows of the trend lane
    add("MintA", decision="shadow", top=12.0)                             # would have been bought, ran 12x
    add("MintB", gates=(MCAP,), dead=2 * HOUR)                            # died within the day
    add("MintC", gates=(TOP10,), top=2.5, dead=30 * HOUR)                 # doubled, died on the second day
    add("MintD", gates=("budget.stale",), vetted=False)                   # never checked, but priced and followed
    complete = cj.rows(None, 0)
    # incomplete rows: each would move a figure if it were counted
    add("MintE", decision="shadow", top=50.0, dead=100, sim=9.0, gappy=1)
    add("MintF", gates=(MCAP,), top=30.0, suspect=1)
    add("MintG", gates=("vet.no_pool",), vetted=False, price=None)        # no price: it cannot be followed
    add("MintH", decision="shadow", looked=False)                         # followed, but not looked at yet
    # other lanes
    add("MintZ", lane="cluster", decision="shadow")
    add("MintY", lane="caller", gates=("pre.banned",), vetted=False, price=None)
    add("MintX", lane="zzz-new-lane", gates=(MCAP,))
    # later looks at a coin already on record are not first sightings, whatever happened to them
    clock.t += 2 * HOUR
    add("MintB", gates=(TOP10,), top=99.0)
    add("MintB", decision="buy", top=99.0, sim=99.0)
    rows = cj.rows(None, 0)

    assert len(rows) == 13 and [r["is_first"] for r in rows] == [1] * 11 + [0, 0]
    assert rows[-1]["decision"] == "buy" and rows[-1]["max_mult"] == 99.0   # followed, yet outside the population
    assert [r["mint"] for r in population(rows)] == ["Mint" + c for c in "ABCDEFGHZYX"]
    assert {r["mint"][4:]: incomplete(r) for r in population(rows)} == {
        "A": False, "B": False, "C": False, "D": False, "E": True, "F": True, "G": True, "H": True,
        "Z": False, "Y": True, "X": False}

    table = lane_table(rows)
    assert [t["lane"] for t in table] == ["caller", "cluster", "trend", "zzz-new-lane"]   # the config's order, then by name
    trend = table[2]
    assert (trend["seen"], trend["complete"], trend["incomplete"], trend["incomplete_share"]) == (8, 4, 4, 0.5)
    assert (trend["vetted"], trend["would_buy"]) == (3, 1)                # A, B, C were checked; only A would be bought
    assert (trend["dead24h"], trend["ge2x"], trend["ge10x"]) == (0.25, 0.5, 0.25)
    assert (trend["sim_n"], trend["sim_mean"], trend["sim_ex_best"]) == (0, None, None)
    # the incomplete rows moved `seen` and the incomplete share, and no other figure
    alone = lane_table(complete)[0]
    assert (alone["seen"], alone["incomplete"], alone["incomplete_share"]) == (4, 0, 0.0)
    moved = {k for k in trend if trend[k] != alone[k]}
    assert moved == {"seen", "incomplete", "incomplete_share"}

    caller = table[0]                                                     # nothing complete: no share is claimed
    assert (caller["seen"], caller["complete"], caller["incomplete_share"], caller["vetted"]) == (1, 0, 1.0, 0)
    assert (caller["dead24h"], caller["ge2x"], caller["ge10x"], caller["sim_mean"]) == (None, None, None, None)
    assert (table[1]["seen"], table[1]["would_buy"], table[1]["ge2x"]) == (1, 1, 0.0)
    assert lane_table(cj.rows("cluster", 0)) == [table[1]] and lane_table([]) == []


def test_gate_table_only_this_with_both_columns(book):
    cj, clock, add = book
    add("MintA", gates=(MCAP, LP), top=5.0)                 # two gates: blocked for both, only-this for neither
    add("MintB", gates=(MCAP,), top=3.0)                    # exactly 3x counts as having run
    add("MintC", gates=(MCAP,), dead=DAY)                   # exactly 24 h counts as dead within 24 h
    add("MintD", gates=(MCAP,), top=4.0, dead=3 * HOUR)     # ran and died the same day: in both columns
    add("MintE", gates=(MCAP,), top=2.99, dead=25 * HOUR)   # neither
    add("MintF", gates=(MCAP,), top=40.0, dead=60, suspect=1)   # doubtful prices: only-this, on neither side
    add("MintG", gates=(LP,), dead=HOUR)
    add("MintH", gates=(MCAP,), vetted=False, top=9.0)      # not fully checked: no part of the gate table
    add("MintI", decision="shadow", top=20.0)               # passed every gate
    add("MintJ", lane="cluster", gates=(MCAP,), top=7.0)
    clock.t += 2 * HOUR
    add("MintB", gates=(TOP10,))                            # a later look: not a first sighting
    table = gate_table(cj.rows(None, 0))

    assert [g["gate"] for g in table] == [MCAP, LP]         # in the order the gates run; nothing for safety.top10
    assert table[0] == {"gate": MCAP, "blocked": 7, "only_this": 6, "only_ge3x": 3, "only_dead24h": 2,
                        "only_incomplete": 1}
    assert table[1] == {"gate": LP, "blocked": 2, "only_this": 1, "only_ge3x": 0, "only_dead24h": 1,
                        "only_incomplete": 0}
    assert gate_table(cj.rows("cluster", 0)) == [{"gate": MCAP, "blocked": 1, "only_this": 1, "only_ge3x": 1,
                                                  "only_dead24h": 0, "only_incomplete": 0}]
    assert gate_table([]) == []
    assert all(g["gate"] in GATES for g in table)


def test_missed_has_counterweight(book, cli):
    cj, clock, add = book
    add("MintX1", gates=(MCAP,), top=6.1)
    add("MintX2", gates=(MCAP, LP), top=4.0)
    add("MintX3", gates=(LP,), top=2.9)
    add("MintX4", gates=(MCAP,), top=8.0, top_after=12 * DAY, m_24h=1.5, m_7d=2.0)   # the high came after day 7
    add("MintX6", gates=(TOP10, LP), top=3.5)               # two gates: neither is weighed for this coin
    for n, died_after in enumerate((HOUR, 2 * HOUR, DAY)):
        add(f"MintD{n}", gates=(MCAP,), dead=died_after)    # the same gate alone kept these three out
    add("MintD3", gates=(MCAP,), dead=30 * HOUR)            # died too late to count
    add("MintD4", gates=(MCAP,), dead=60, gappy=1)          # incomplete: in no count
    add("MintD5", gates=(MCAP, LP), dead=60)                # not stopped by that gate alone
    add("MintS1", decision="shadow", top=10.0)              # would have been bought: not a miss
    add("MintS2", decision="buy", top=30.0)
    add("MintU1", gates=("budget.no_key",), vetted=False, top=5.0)
    add("MintU2", gates=("budget.no_key",), vetted=False, dead=HOUR)
    add("MintU3", gates=("budget.no_key",), vetted=False, dead=2 * HOUR)
    add("MintI1", gates=(MCAP,), top=40.0, suspect=1)       # ran on prices that cannot be trusted
    add("MintN1", gates=("vet.no_pool",), vetted=False, price=None)
    rows = cj.rows(None, 0)

    found, lines = missed(rows)
    assert [v["mint"] for v in found] == ["MintX4", "MintX1", "MintU1", "MintX2", "MintX6", "MintI1"]
    x4, x1, u1, x2, x6, i1 = found
    assert (x1["gates"], x1["sole"], x1["incomplete"]) == ([MCAP], True, False)
    assert (x1["max_7d"], x1["max_7d_floor"], x1["max_mult"]) == (6.1, False, 6.1)
    assert (x4["max_7d"], x4["max_7d_floor"], x4["max_mult"]) == (2.0, True, 8.0)   # first week: at least the 7-day mark
    assert (x2["gates"], x2["sole"]) == ([MCAP, LP], False) and (x6["gates"], x6["sole"]) == ([TOP10, LP], False)
    assert (u1["gates"], u1["sole"], u1["vetted"]) == (["budget.no_key"], False, False)   # never checked: no "sole"
    assert (i1["sole"], i1["incomplete"]) == (True, True)                 # listed last, flagged
    assert lines == [f"{MCAP} also sole-blocked 3 coins that died within 24 h.",
                     "budget.no_key also left 2 coins unchecked that died within 24 h."]
    # the list and the gate table tell the same story
    gate = {g["gate"]: g for g in gate_table(rows)}[MCAP]
    assert gate["only_dead24h"] == 3
    assert gate["only_ge3x"] == len([v for v in found if v["sole"] and not v["incomplete"] and v["gates"] == [MCAP]]) == 2

    found, lines = missed(rows, 2.9)                        # a lower bar lists one more coin and weighs its gate too
    assert "MintX3" in [v["mint"] for v in found]
    assert lines[-1] == f"{LP} also sole-blocked 0 coins that died within 24 h." and len(lines) == 3
    assert missed(rows, 41) == ([], [])
    assert missed(cj.rows("cluster", 0)) == ([], [])
    add("MintX5", gates=(LP,), top=3.0)
    add("MintD6", gates=(LP,), dead=HOUR)
    assert missed(cj.rows(None, 0))[1][-1] == f"{LP} also sole-blocked 1 coin that died within 24 h."

    out = cli("journal", "missed")
    assert out.count("POPULATION") == 1
    table = table_after(out, 0)
    assert table[0].split() == ["symbol", "lane", "seen", "max", "x", "7d/30d", "failing", "gates", "sole?"]
    assert coins(table) == ["X4", "X1", "U1", "X2", "X6", "X5", "I1"]
    day = time.strftime("%Y-%m-%d", time.gmtime(clock.t))
    assert table[1].split() == ["X4", "trend", day, ">=2.0", "/", "8.0", MCAP, "yes"]
    assert table[2].split() == ["X1", "trend", day, "6.1", "/", "6.1", MCAP, "yes"]
    assert table[3].split()[3:] == ["5.0", "/", "5.0", "budget.no_key", "-"]
    assert table[4].split()[3:] == ["4.0", "/", "4.0", MCAP + ",", "no"] and table[5].split() == [LP]
    assert table[5].index(LP) == table[4].index(MCAP) == table[0].index("failing gates")   # the second gate, in its column
    assert table[6].split()[3:] == ["3.5", "/", "3.5", TOP10 + ",", "no"] and table[7].split() == [LP]
    assert table[8].split()[3:] == ["3.0", "/", "3.0", LP, "yes"]
    assert table[9].split()[3:] == ["40.0", "/", "40.0", "?", MCAP, "yes"] and len(table) == 10
    assert f"{MCAP} also sole-blocked 3 coins that died within 24 h." in out.splitlines()
    assert f"{LP} also sole-blocked 1 coin that died within 24 h." in out.splitlines()
    assert "budget.no_key also left 2 coins unchecked that died within 24 h." in out.splitlines()
    assert "X3" not in out and "S1" not in out
    assert line_with(out, "MISSED") == "MISSED: skipped coins that later reached 3x or more"
    assert max(map(len, out.splitlines())) < 80

    out = cli("journal", "missed", "--min-mult", "2.5")     # the bar is the owner's to set
    assert coins(table_after(out, 0)) == ["X4", "X1", "U1", "X2", "X6", "X5", "X3", "I1"]
    assert line_with(out, "MISSED").endswith("reached 2.5x or more")
    out = cli("journal", "missed", "--min-mult", "500")
    assert "No skipped coin reached 500x in the last 30 days." in out and "POPULATION" not in out
    assert "sole-blocked" not in out
    assert "--min-mult must be above 0" in cli("journal", "missed", "--min-mult", "0", code=1)


def test_sim_mean_without_best_and_label(book, cli):
    cj, clock, add = book
    add("MintA", decision="shadow", sim=0.5, dead=HOUR)
    add("MintB", decision="buy", sim=1.0)
    add("MintC", decision="shadow", sim=3.0)
    add("MintD", decision="shadow")                         # still being followed: not finished
    add("MintE", gates=(MCAP,), sim=40.0)                   # a skipped coin is never part of it
    add("MintF", decision="shadow", sim=50.0, suspect=1)    # nor is an incomplete row
    add("MintG", lane="cluster", decision="shadow", sim=0.8)
    add("MintH", lane="dip", decision="buy")
    dip, cluster, trend = lane_table(cj.rows(None, 0))
    assert (trend["would_buy"], trend["sim_n"]) == (4, 3)
    assert trend["sim_mean"] == pytest.approx(1.5) and trend["sim_ex_best"] == pytest.approx(0.75)
    assert trend["sim_label"] == "sample fills: optimistic"
    assert (cluster["sim_n"], cluster["sim_mean"], cluster["sim_ex_best"]) == (1, 0.8, None)   # nothing left without it
    assert (dip["sim_n"], dip["sim_mean"], dip["sim_ex_best"]) == (0, None, None)

    out = cli("journal")
    assert line_with(out, "trend", "x ").split() == ["trend", "3", "1.50x", "0.75x", "[sample", "fills:", "optimistic]"]
    assert line_with(out, "cluster", "[").split() == ["cluster", "1", "0.80x", "-", "[sample", "fills:", "optimistic]"]
    assert line_with(out, "dip", "[").split() == ["dip", "0", "-", "-", "[sample", "fills:", "optimistic]"]
    assert table_after(out, 0)[4].split() == ["lane", "finished", "exits", "banked", "without", "best"]


# ── the command ──────────────────────────────────────────────

def test_cli_empty_headers_and_overflow_line(tmp_path, monkeypatch, cli):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "80")
    for args in (("journal",), ("journal", "missed"), ("journal", "--live"), ("journal", "--lane", "trend")):
        assert "no candidates yet" in cli(*args).splitlines()
    assert not (tmp_path / "data").exists()                 # a fresh checkout stays as it was: nothing is created
    cj = CandidateJournal.for_mode("paper", CFG)            # the file the bot writes, still empty
    out = cli("journal")
    assert "no candidates yet" in out.splitlines() and "POPULATION" not in out
    assert line_with(out, "CANDIDATE JOURNAL") == f"CANDIDATE JOURNAL · paper money · {Path('data') / 'paper-candidates.sqlite'}"

    clock = Clock(NOW - 2 * DAY)
    add = Book(CandidateJournal(cj.file, CFG, clock), clock)
    add("MintA", decision="shadow", top=12.0)
    add("MintB", gates=(MCAP,), dead=2 * HOUR)
    add("MintC", gates=(MCAP, LP), top=2.5)
    add("MintD", gates=("vet.no_pool",), vetted=False, price=None)
    add("MintE", lane="celebrity", decision="buy", top=1.2)
    clock.t = NOW - 40 * DAY
    add("MintO", lane="dip", decision="buy", top=3.0)       # older than the default 30 days

    out = cli("journal")
    lines = out.splitlines()
    assert "no candidates yet" not in out and "OVERFLOW" not in out
    assert line_with(out, "first seen") == "first seen in the last 30 days · 5 first sightings"
    assert out.count(jstats.POPULATION[0]) == 2 and out.count(jstats.POPULATION[1]) == 2   # one header per table
    lane = table_after(out, 0)
    assert lane[0].split() == ["lane", "seen", "vetted", "would-buy", "incomplete", "dead24h", ">=2x", ">=10x"]
    assert lane[1].split() == ["celebrity", "1", "1", "1", "0%", "0%", "0%", "0%"]
    assert lane[2].split() == ["trend", "4", "3", "1", "25%", "33%", "67%", "33%"]
    assert lane[3].split() == ["lane", "finished", "exits", "banked", "without", "best"] and "dip" not in out
    assert lane[4].split() == ["celebrity", "0", "-", "-", "[sample", "fills:", "optimistic]"]
    gate = table_after(out, 1)
    assert gate[0].split() == ["of", "the", "only-this", "coins:"]
    assert gate[1].split() == ["gate", "blocked", "only-this", ">=3x", "dead", "in", "24h", "incomplete"]
    assert gate[2].split() == [MCAP, "2", "1", "0", "1", "0"] and gate[3].split() == [LP, "1", "0", "0", "0", "0"]
    assert gate[0].index("of the") == gate[1].index(">=3x")              # the group title sits over its columns
    assert line_with(out, MCAP, GATES[MCAP]) and line_with(out, LP, GATES[LP])   # the gate names in plain words
    assert max(map(len, lines)) < 80 and all(l == l.rstrip() for l in lines)     # fits a narrow terminal, tidy

    assert table_after(cli("journal", "--days", "60"), 0)[1].split()[:2] == ["celebrity", "1"]
    assert "dip" in cli("journal", "--days", "60") and "6 first sightings" in cli("journal", "--days", "60")
    out = cli("journal", "--lane", "celebrity")
    assert line_with(out, "first seen").endswith("1 first sighting · lane celebrity")
    assert [l.split()[0] for l in table_after(out, 0)[:2]] == ["lane", "celebrity"] and "trend" not in out
    assert "there is no gate table" in out and out.count("POPULATION") == 1      # nothing failed a gate in that lane
    assert "no candidates in the last 30 days for lane cluster" in cli("journal", "--lane", "cluster")
    assert "no candidates in the last 1 day" in cli("journal", "--days", "1")
    assert "--days must be 1 or more" in cli("journal", "--days", "0", code=1)
    assert "no candidates yet" in cli("journal", "--live")                  # paper and real money are separate files
    assert not Path("data", "live-candidates.sqlite").exists()

    # first sightings above the daily limit are counted by the journal, and every view says so
    full = CandidateJournal(cj.file, config.merge(CFG, {"journal": {"max_new_per_day": 0}}), clock)
    for n in range(2):
        assert full.record(Candidate(mint=f"MintP{n}", lane="trend", price=1.0)) is None    # 40 days ago
    clock.t = NOW - HOUR
    for n in range(3):
        assert full.record(Candidate(mint=f"MintQ{n}", lane="trend", price=1.0)) is None
    out = cli("journal")
    assert line_with(out, "OVERFLOW").startswith("OVERFLOW: 3 first sightings in the last 30 days came after the")
    assert "daily limit of 1,500 rows" in " ".join(out.split()) and "in no figure above" in " ".join(out.split())
    assert table_after(out, 0)[2].split()[:2] == ["trend", "4"]             # the tables themselves are as before
    assert line_with(cli("journal", "--days", "60"), "OVERFLOW").startswith("OVERFLOW: 5 first sightings in the last 60")
    assert line_with(cli("journal", "missed", "--min-mult", "2"), "OVERFLOW").startswith("OVERFLOW: 3 first")
    assert max(map(len, out.splitlines())) < 80


def test_missed_by_mint(book, cli):
    cj, clock, add = book
    assert "no candidates yet" in cli("journal", "missed", "--mint", "MintNEW")
    assert "MintNEW: never a candidate" in cli("journal", "missed", "--mint", "MintNEW").splitlines()
    clock.t = NOW - 40 * DAY
    add("MintOLD", gates=(LP,), top=9.0)
    clock.t = NOW - 20 * DAY
    add("MintAAA", gates=(MCAP,), top=6.1, reason="market cap is 39 times the liquidity (limit 30)")
    clock.t = NOW - 2 * DAY
    add("MintAAA", gates=(MCAP, LP))                        # seen again: a later look, not followed
    add("MintBBB", gates=(TOP10,), top=7.0, dead=HOUR)
    clock.t = NOW - DAY
    add("MintAAA", lane="celebrity", decision="buy", top=1.4, reason="posted by @someone")
    before = everything(cj)

    out = cli("journal", "missed", "--mint", "MintAAA")
    assert "never a candidate" not in out and "BBB" not in out and "OLD" not in out
    assert out.count("POPULATION") == 1
    assert line_with(out, "MintAAA") == "AAA · MintAAA" and "3 rows on record, oldest first" in out.splitlines()
    heads = [l for l in out.splitlines() if " UTC · " in l]
    assert [h.split(" · ")[1:] for h in heads] == [["trend", "skipped", "first sighting"], ["trend", "skipped"],
                                                   ["celebrity", "bought", "first sighting"]]
    assert heads[0].startswith(time.strftime("%Y-%m-%d %H:%M", time.gmtime(NOW - 20 * DAY)) + " UTC")
    assert [l.split(None, 2)[2] for l in out.splitlines() if l.strip().startswith("stopped by")] == [
        f"{MCAP} (the only failing gate)", f"{MCAP}, {LP}"]
    assert [l.split(None, 1)[1] for l in out.splitlines() if l.strip().startswith("reason")] == [
        "market cap is 39 times the liquidity (limit 30)", "posted by @someone"]
    assert [l.split(None, 2)[2] for l in out.splitlines() if l.strip().startswith("since then")] == [
        "highest 6.1x in the first 7 days, 6.1x in 30 days", "not followed: only first sightings and buys are",
        "highest 1.4x in the first 7 days, 1.4x in 30 days"]
    assert line_with(out, MCAP, GATES[MCAP])
    assert max(map(len, out.splitlines())) < 80
    assert cli("journal", "--mint", "MintAAA") == out       # the coin view, with or without the word `missed`

    out = cli("journal", "missed", "--mint", "MintAAA", "--days", "7")
    assert "2 rows in the last 7 days, oldest first" in out.splitlines() and "6.1x" not in out
    assert "MintZZZ: never a candidate" in cli("journal", "missed", "--mint", "MintZZZ").splitlines()
    assert "MintOLD: never a candidate in the last 7 days" in cli("journal", "missed", "--mint", "MintOLD", "--days", "7").splitlines()
    assert "9.0x in 30 days" in cli("journal", "missed", "--mint", "MintOLD")     # one coin: its whole record, however old
    assert "OLD" not in cli("journal", "missed")            # (the lists themselves look back 30 days)
    lines = cli("journal", "missed", "--mint", "MintBBB").splitlines()
    at = lines.index("    since then   highest 7.0x in the first 7 days, 7.0x in 30 days")
    assert lines[at + 1] == "                 died within 24 h"
    assert "MintAAA: never a candidate" in cli("journal", "missed", "--mint", "MintAAA", "--live").splitlines()

    # a coin that arrived after the daily limit was only counted: "never" is then said with that caveat
    full = CandidateJournal(cj.file, config.merge(CFG, {"journal": {"max_new_per_day": 0}}), clock)
    assert full.record(Candidate(mint="MintLATE", lane="trend", price=1.0)) is None
    out = cli("journal", "missed", "--mint", "MintLATE")
    assert "MintLATE: never a candidate" in out.splitlines()
    assert "OVERFLOW: 1 first sighting on record" in out and "this coin may have been among them" in " ".join(out.split())
    assert everything(cj) != before and len(everything(cj)) == len(before) + 1    # only that overflow counter is new


def test_views_flag_what_cannot_be_trusted(book, cli):
    cj, clock, add = book
    add("MintA", gates=(MCAP,), top=6.0, gappy=1)
    add("MintB", gates=("vet.timeout",), vetted=False, price=None)
    add("MintC", decision="shadow", looked=False)
    add("MintD", gates=(MCAP,), top=9.0, top_after=10 * DAY)              # no mark kept from its first week
    lines = cli("journal", "--mint", "MintA").splitlines()
    at = lines.index("    since then   highest 6.0x in the first 7 days, 6.0x in 30 days")
    assert lines[at + 1] == "                 price record incomplete: not a reliable figure"
    out = cli("journal", "--mint", "MintB")
    assert "stopped by   vet.timeout (never fully checked)" in out and "not followed: no price at that moment" in out
    assert "since then   followed, no price mark yet" in cli("journal", "--mint", "MintC")
    assert "highest at least 1.0x in the first 7 days, 9.0x in 30 days" in cli("journal", "--mint", "MintD")
    table = table_after(cli("journal", "missed"), 0)
    assert coins(table) == ["D", "A"]                       # the reliable row first
    assert table[1].split()[3:] == [">=1.0", "/", "9.0", MCAP, "yes"]
    assert table[2].split()[3:] == ["6.0", "/", "6.0", "?", MCAP, "yes"]

    # a symbol in wide characters (two screen cells each) keeps the columns straight
    add("MintF", gates=(LP,), top=5.0, symbol="\u72d7" * 4)
    table = table_after(cli("journal", "missed"), 0)
    assert coins(table) == ["D", "\u72d7" * 4, "A"]
    assert {cell_len(l[:l.index("trend")]) for l in table[1:]} == {10} and table[0].index("lane") == 10
    # a coin's symbol is whatever its maker typed: it must not break the table or steer the terminal
    add("MintE", gates=(LP,), top=7.0, symbol="E\x1b[2JVIL\nUP :fire: [bold]", reason="line one\nline two")
    out = cli("journal", "missed")
    table = table_after(out, 0)
    assert "\x1b" not in out and coins(table) == ["D", "E", "\u72d7" * 4, "A"]
    assert table[2].startswith("E [2JVIL UP  trend")        # cut to twelve characters, on one line
    out = cli("journal", "--mint", "MintE")
    assert "E [2JVIL UP :fire: [bold] \u00b7 MintE" in out.splitlines() and "    reason       line one line two" in out.splitlines()


def test_journal_command_reads_only_and_stays_offline(book, cli):
    cj, clock, add = book
    add("MintA", decision="shadow", top=12.0, sim=2.0)
    add("MintB", gates=(MCAP,), top=5.0)
    add("MintC", gates=(MCAP,), dead=HOUR)
    cj.put("overflow:" + time.strftime("%Y-%m-%d", time.gmtime(NOW)), 4)
    before, files = everything(cj), sorted(p.name for p in Path("data").iterdir())
    for args in (("journal",), ("journal", "--lane", "trend", "--days", "7"), ("journal", "missed"),
                 ("journal", "missed", "--mint", "MintB"), ("journal", "missed", "--mint", "MintNONE")):
        assert "OVERFLOW: 4" in cli(*args)                  # (the autouse fixture fails any connection attempt)
    assert everything(cj) == before
    assert sorted(p.name for p in Path("data").iterdir()) == files
    assert cj.record(Candidate(mint="MintD", lane="trend", price=1.0)) is not None    # the bot's own writer is not held up

    source = inspect.getsource(jstats)
    for word in ("httpx", "socket", "urllib", "requests", "aiohttp", "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE",
                 ".put(", ".record(", ".save_marks(", ".prune(", ".commit("):
        assert word not in source, f"jstats.py must only read ({word})"
    assert sorted(re.findall(r"\.execute\(\s*\"(\w+)", source)) == ["PRAGMA", "SELECT", "SELECT"]
    assert jstats.MINT_ROWS.startswith("SELECT ")
    assert "query_only = ON" in source and "import ctmc.strategy" not in source and "from ctmc.strategy" not in source

    # a file that is not a journal is reported in plain words, not as a traceback
    Path("data", "live-candidates.sqlite").write_text("this is not a database")
    out = cli("journal", "--live", code=1)
    assert line_with(out, "journal:").startswith("journal: the file could not be read (DatabaseError")
