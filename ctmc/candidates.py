"""Candidate journal: every coin a lane looked at, bought or not, and why.

One row per decision (buy, shadow = would have bought, skip), with the gate that stopped it,
every other gate it failed and the values the gates measured at that moment. The outcome
tracker (ctmc/outcomes.py) then follows the price, so a rule can be judged on everything the
bot saw - the coins that died as well as the ones that ran.

It lives in a file of its own (data/paper-candidates.sqlite, data/live-candidates.sqlite), never
blocks or delays a trade, and `record` never raises.

  first sighting   the first row per (lane, coin) inside `journal.population_window_days`. Only
                   these rows and real buys are followed afterwards and counted in statistics.
  repeat           the same lane, coin, decision and gate again inside `journal.dedupe_minutes`:
                   one counter goes up on the row already written, nothing else happens.
  untracked        a row without a price cannot be followed. It is kept and shown in every
                   report, and it never counts as a win.
  overflow         above `journal.max_new_per_day` first sightings a day, new ones are only
                   counted (key "overflow:<day>"), so nothing is dropped silently.

In code the word `journal` alone means the store's events table; this is the CANDIDATE journal.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import sqlite3
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ctmc.config import DEFAULTS

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, day TEXT NOT NULL,
  mint TEXT NOT NULL, symbol TEXT DEFAULT '', lane TEXT NOT NULL, signal TEXT DEFAULT '',
  mode TEXT NOT NULL,                      -- paper | live
  decision TEXT NOT NULL,                  -- buy | shadow | skip
  is_first INTEGER DEFAULT 0, repeats INTEGER DEFAULT 0,
  vetted INTEGER DEFAULT 0,                -- 1 = full gate vector present
  gate TEXT DEFAULT '', failed TEXT DEFAULT '[]', sole TEXT DEFAULT '',
  reason TEXT DEFAULT '', profile TEXT DEFAULT '', rules TEXT DEFAULT '',
  price REAL, mcap REAL, liquidity REAL, volume_h1 REAL, age_min REAL, ratio REAL,
  trip_pct REAL, trip_usd REAL,
  lp_locked_pct REAL, top10_pct REAL, single_pct REAL, dev_pct REAL, insider_pct REAL, holders INTEGER,
  size_usd REAL, te REAL, latency_s REAL,
  features TEXT DEFAULT '{}');             -- JSON: tag, list inputs, hack level, would_fit, wait_s, origin_unknown
CREATE INDEX IF NOT EXISTS cand_lane_first ON candidates(lane, is_first, ts);
CREATE INDEX IF NOT EXISTS cand_mint ON candidates(mint, lane, ts);
CREATE TABLE IF NOT EXISTS outcomes (
  cand_id INTEGER PRIMARY KEY, ref_price REAL NOT NULL, next_due REAL,
  pair TEXT DEFAULT '', suspect INTEGER DEFAULT 0,
  last_ts REAL, last_price REAL, n_samples INTEGER DEFAULT 0, misses INTEGER DEFAULT 0,
  gappy INTEGER DEFAULT 0, max_gap_s REAL DEFAULT 0,
  max_mult REAL DEFAULT 1, max_ts REAL, min_mult REAL DEFAULT 1, min_ts REAL,
  t_2x REAL, t_half REAL, t_dead REAL,
  m_1h REAL, m_6h REAL, m_24h REAL, m_7d REAL, m_30d REAL,
  status TEXT DEFAULT 'open',              -- open | dead | done
  sim_base REAL, sim_rules TEXT DEFAULT '');   -- banked multiple of the configured exits, set at the end
CREATE INDEX IF NOT EXISTS out_due ON outcomes(status, next_due);
CREATE TABLE IF NOT EXISTS cand_path (cand_id INTEGER NOT NULL, t_s INTEGER NOT NULL, mult REAL NOT NULL,
  PRIMARY KEY (cand_id, t_s)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS jkv (key TEXT PRIMARY KEY, value TEXT);
"""

WOULD_BUY = ("buy", "shadow")     # decisions that passed every check: bought, or would have been
RULE_SECTIONS = ("universe", "safety", "checks", "exits", "profiles")    # what a rules version is made of
REPEAT_KEEP_DAYS = 90             # repeat rows and overflow counters older than this are pruned
PRUNE_BATCH = 500                 # repeat rows per DELETE of the prune: the write lock is held only this long
PRUNE_PATH_BATCH = 20             # candidates whose stored paths go per DELETE (each at most path_max_points)
PRUNE_PAUSE_S = 0.02              # pause between those DELETEs in the tracker's thread, so a waiting write gets in
# columns filled from the values the gates measured (GateVector.values) and from the safety facts
MARKET_COLUMNS = ("mcap", "liquidity", "volume_h1", "age_min", "ratio")
FACT_COLUMNS = ("lp_locked_pct", "top10_pct", "single_pct", "dev_pct", "insider_pct", "holders")
# the outcome columns the tracker may write (save_marks)
OUTCOME_FIELDS = frozenset((
    "next_due", "pair", "suspect", "last_ts", "last_price", "n_samples", "misses", "gappy", "max_gap_s",
    "max_mult", "max_ts", "min_mult", "min_ts", "t_2x", "t_half", "t_dead",
    "m_1h", "m_6h", "m_24h", "m_7d", "m_30d", "status", "sim_base", "sim_rules"))

# Every reason a candidate can be turned down: stable code -> short label for tables and messages.
GATES: dict[str, str] = {
    "pre.not_ready": "bot still starting up",
    "pre.banned": "coin is banned",
    "size.daily_limit": "daily loss limit hit during the checks",
    "protect.halt": "kill switch is on",
    "protect.paused": "buying is paused",
    "protect.cooldown": "coin is cooling down",
    "protect.benched": "source is benched",
    "protect.day_cap": "daily buy cap reached",
    "protect.signal_cap": "daily cap for this source reached",
    "protect.other": "blocked by a protection",
    "leader.guard": "leader coins falling or stale",
    "vet.timeout": "checks took too long",
    "vet.no_pool": "no tradable pool",
    "vet.rugcheck_unavailable": "safety report unavailable",
    "universe.liquidity": "liquidity too thin",
    "universe.volume_h1": "1h volume too low",
    "universe.pair_age": "pool too young",
    "universe.mcap_liq": "market cap too large for its liquidity",
    "trip.no_route": "no sell route",
    "trip.rate_limited": "cost quote rate-limited",
    "trip.cost": "buy-then-sell costs too much",
    "safety.mint_authority": "mint authority not revoked",
    "safety.freeze_authority": "freeze authority not revoked",
    "safety.rugged": "flagged as rugged",
    "safety.token2022": "risky token extension",
    "safety.transfer_fee": "transfer tax",
    "safety.mutable_metadata": "name or image can be changed",
    "safety.score": "risk score too high",
    "safety.danger": "danger-level risk",
    "safety.lp_locked": "liquidity not locked",
    "safety.no_market": "no pool with real liquidity",
    "safety.holders_unknown": "holder data missing",
    "safety.holders": "too few holders",
    "safety.single_holder": "one wallet holds too much",
    "safety.top10": "top 10 wallets hold too much",
    "safety.dev_unknown": "dev balance unknown",
    "safety.dev": "dev holds too much",
    "safety.creator_tokens": "creator is a serial launcher",
    "safety.insiders": "insiders hold too much",
    "safety.parser": "safety report could not be read",
    "clusters.unknown": "holder funding history incomplete",
    "market.price": "price missing, stale or divergent",
    "market.large": "outside early cap range",
    "market.momentum": "waiting for stronger activity",
    "market.invalid": "invalid market data",
    "entry.stale": "entry checks expired",
    "jupiter.audit": "Jupiter token warning",
    "safety.incomplete": "insufficient safety information",
    "size.exposure": "total exposure limit reached",
    "clusters.linked": "top holders are linked",
    "clusters.timeout": "holder-link check took too long",
    "hype.grok": "second opinion said no",
    "smart.objection": "smart money objects",
    "caller.unconfirmed": "caller not confirmed by smart money",
    "hack.block": "possible hacked account",
    "hack.compromised": "account marked compromised",
    "hack.origin": "source account is blocked",
    "hack.report": "post is a hack report, not a call",
    "size.vault_unreadable": "vault record unreadable",
    "size.vault_short": "cash below the locked vault amount",
    "size.vault_moved": "vault moved while the bot runs",
    "size.slots": "all position slots full",
    "size.no_cash": "no free cash outside the reserve",
    "size.cost": "fees would eat the position",
    "budget.discovery": "discovery lanes hold their share",
    "budget.reserved": "last slot kept for a celebrity post",
    "budget.day": "lane reached its buys for today",
    "budget.no_key": "no Jupiter key - not checked",
    "budget.queue_full": "check queue full - not checked",
    "budget.stale": "waited too long - not checked",
    "broker.failed": "buy order failed",
}

# how a refusal text of Protections.check_entry starts -> its gate code
_PROTECT_STARTS = (("kill switch", "protect.halt"), ("paused until", "protect.paused"),
                   ("cooling down", "protect.cooldown"), ("daily cap of", "protect.day_cap"),
                   ("daily cap for", "protect.signal_cap"))


def protect_code(reason: str) -> str:
    """The gate code for a refusal text of `Protections.check_entry` (one code per kind of brake)."""
    text = (reason or "").strip().lower()
    for start, code in _PROTECT_STARTS:
        if text.startswith(start):
            return code
    return "protect.benched" if "benched" in text else "protect.other"


def _num(x) -> float | None:
    """A finite number, or None for anything else (missing, text, NaN, infinity)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and not isinstance(x, bool) else None


def day_of(ts: float) -> str:
    """The UTC day a moment falls on, as YYYY-MM-DD (the `day` column and the overflow keys)."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


@dataclass
class GateVector:
    """Every gate a candidate failed, in the order the gates ran, plus the values they measured.

    `values` carries the market numbers behind the gates under these names: mcap, liquidity,
    volume_h1, age_min, ratio (market cap / liquidity). Anything else in it is kept as a feature.
    """

    failed: list[str] = field(default_factory=list)
    values: dict[str, float | None] = field(default_factory=dict)

    def fail(self, code: str) -> None:
        if code and code not in self.failed:
            self.failed.append(code)

    @property
    def first(self) -> str:
        """The gate that stopped it ("" when it passed)."""
        return self.failed[0] if self.failed else ""

    @property
    def sole(self) -> str:
        """The failed gate when it was the only one ("" when none or several failed)."""
        return self.failed[0] if len(self.failed) == 1 else ""


@dataclass
class Candidate:
    """One look at one coin by one lane, and what was decided."""

    mint: str
    lane: str
    signal: str = ""
    mode: str = "paper"                   # paper | live
    symbol: str = ""
    decision: str = "skip"                # buy | shadow (would have bought) | skip
    reason: str = ""
    profile: str = ""
    vetted: bool = False                  # True = every static gate was evaluated (full gate vector)
    gates: GateVector = field(default_factory=GateVector)
    facts: dict = field(default_factory=dict)       # Verdict.facts of the safety check
    price: float | None = None            # USD at the moment of the look; None = cannot be followed
    trip: float | None = None             # quoted buy-then-sell cost as a fraction; None = no quote
    trip_usd: float | None = None         # order size that quote was taken at
    size_usd: float = 0.0
    te: float = 0.0                       # tradable bankroll at that moment
    latency_s: float | None = None
    features: dict = field(default_factory=dict)


def rules_version(cfg: dict, lane: str) -> str:
    """Eight hex characters that change whenever a rule deciding a candidate changes: the
    universe, safety, checks, exits and profiles sections plus the lane's own section."""
    cfg = cfg or {}
    body = {name: cfg.get(name) for name in RULE_SECTIONS}
    body["lane"] = (cfg.get("lanes") or {}).get(lane)
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]


class CandidateJournal:
    """The candidate journal file. `cfg` is the whole config (the `journal` section sets the
    windows and limits; the rule sections make the rules version)."""

    def __init__(self, path, cfg: dict | None = None, clock=time.time) -> None:
        self.cfg = cfg or {}
        own = self.cfg.get("journal") or {}
        self.j = {**DEFAULTS["journal"], **{k: v for k, v in own.items() if v is not None}}
        self.clock = clock
        self.errors, self.last_error = 0, ""              # what `record` swallowed, for whoever wants to log it
        self._recent: OrderedDict[tuple, tuple[int | None, float]] = OrderedDict()   # repeat memory, oldest first
        self._day, self._new = "", 0                      # first sightings written on the current UTC day
        self._rules: dict[str, str] = {}
        self.file = path if str(path) == ":memory:" else Path(path)     # (`path` is the price-path reader below)
        if isinstance(self.file, Path):
            self.file.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.file, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    @classmethod
    def for_mode(cls, mode: str, cfg: dict | None = None, folder: str = "data") -> "CandidateJournal":
        return cls(Path(folder) / f"{mode}-candidates.sqlite", cfg)

    def close(self) -> None:
        self.db.close()

    def rules(self, lane: str) -> str:
        """The current rules version for a lane (worked out once per lane)."""
        if lane not in self._rules:
            self._rules[lane] = rules_version(self.cfg, lane)
        return self._rules[lane]

    # ── writing ──────────────────────────────────────────────
    def record(self, c: Candidate) -> int | None:
        """Write one decision. Returns the new row's id, or None for a repeat, an overflow or an
        error. Never raises: the journal must not be able to disturb a trade."""
        try:
            return self._record(c)
        except Exception as exc:
            self.errors += 1
            self.last_error = f"{exc.__class__.__name__}: {exc}"
            return None

    def _record(self, c: Candidate) -> int | None:
        now = self.clock()
        gate, buy = c.gates.first, c.decision == "buy"
        key = (c.lane, c.mint, c.decision, gate)
        dedupe_s = float(self.j["dedupe_minutes"]) * 60
        while self._recent and now - next(iter(self._recent.values()))[1] >= dedupe_s:
            self._recent.popitem(last=False)
        if not buy and key in self._recent:               # an identical repeat: one UPDATE, nothing else
            row_id = self._recent[key][0]
            if row_id is not None:
                self.db.execute("UPDATE candidates SET repeats = repeats + 1 WHERE id = ?", (row_id,))
            return None

        window = now - float(self.j["population_window_days"]) * 86400
        first = self.db.execute("SELECT 1 FROM candidates WHERE mint = ? AND lane = ? AND ts >= ? LIMIT 1",
                                (c.mint, c.lane, window)).fetchone() is None
        day = day_of(now)
        if first and not buy and self._new_today(day) >= int(self.j["max_new_per_day"]):
            self.db.execute("INSERT INTO jkv (key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE "
                            "SET value = CAST(value AS INTEGER) + 1", (f"overflow:{day}",))
            self._recent[key] = (None, now)               # counted once; its repeats cost nothing
            return None

        values, facts = c.gates.values or {}, c.facts or {}
        features = dict(c.features or {})
        spare_values = {k: v for k, v in values.items() if k not in MARKET_COLUMNS and v is not None}
        spare_facts = {k: v for k, v in facts.items() if k not in FACT_COLUMNS and v is not None}
        if spare_values:
            features["values"] = spare_values
        if spare_facts:
            features["facts"] = spare_facts
        price, trip = _num(c.price), _num(c.trip)
        holders = _num(facts.get("holders", values.get("holders")))
        row = {
            "ts": now, "day": day, "mint": c.mint, "symbol": c.symbol or "", "lane": c.lane,
            "signal": c.signal or "", "mode": c.mode, "decision": c.decision, "is_first": int(first),
            "vetted": int(bool(c.vetted)), "gate": gate, "failed": json.dumps(list(c.gates.failed)),
            "sole": c.gates.sole, "reason": c.reason or "", "profile": c.profile or "", "rules": self.rules(c.lane),
            "price": price, "trip_pct": None if trip is None else trip * 100, "trip_usd": _num(c.trip_usd),
            **{k: _num(values.get(k, facts.get(k))) for k in MARKET_COLUMNS},
            **{k: _num(facts.get(k, values.get(k))) for k in FACT_COLUMNS if k != "holders"},
            "holders": None if holders is None else int(holders),
            "size_usd": _num(c.size_usd) or 0.0, "te": _num(c.te) or 0.0, "latency_s": _num(c.latency_s),
            "features": json.dumps(features, default=str),
        }
        insert = f"INSERT INTO candidates ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})"
        if (first or buy) and price is not None and price > 0:     # followed afterwards
            if trip is None or trip < 0:
                trip = float((self.cfg.get("checks") or {}).get("assumed_round_trip_pct", 3)) / 100
            with self._txn():
                row_id = self.db.execute(insert, list(row.values())).lastrowid
                self.db.execute("INSERT INTO outcomes (cand_id, ref_price, next_due) VALUES (?,?,?)",
                                (row_id, price * (1 + trip / 2), now))
        else:
            row_id = self.db.execute(insert, list(row.values())).lastrowid
        if first and self._day == day:
            self._new += 1
        if not buy:
            self._recent[key] = (row_id, now)
        return row_id

    def _new_today(self, day: str) -> int:
        """First sightings already written on this UTC day (read from the file once per day)."""
        if day != self._day:
            n, cur = 0, self.db.execute("SELECT day, is_first FROM candidates ORDER BY id DESC")
            for r in cur:
                if r["day"] < day:                        # newest first: stop at yesterday's rows
                    break
                n += 1 if r["day"] == day and r["is_first"] else 0
            cur.close()
            self._day, self._new = day, n
        return self._new

    @contextlib.contextmanager
    def _txn(self):
        self.db.execute("BEGIN")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                self.db.execute("ROLLBACK")
            raise

    def save_marks(self, updates: list[tuple[int, dict]], points: list[tuple[int, int, float]]) -> None:
        """Everything one price call produced, in ONE transaction: `updates` is (candidate id,
        outcome fields), `points` is (candidate id, seconds since its row, multiple)."""
        if not updates and not points:
            return
        for _, fields in updates:
            unknown = set(fields) - OUTCOME_FIELDS
            if unknown:
                raise ValueError(f"not outcome columns: {sorted(unknown)}")
        with self._txn():
            for cand_id, fields in updates:
                if fields:
                    self.db.execute(f"UPDATE outcomes SET {', '.join(f'{k} = ?' for k in fields)} WHERE cand_id = ?",
                                    [*fields.values(), cand_id])
            self.db.executemany("INSERT OR REPLACE INTO cand_path (cand_id, t_s, mult) VALUES (?,?,?)", points)

    def prune(self, now: float, pause: float = 0.0) -> int:
        """Daily housekeeping; returns how many rows went. Deleted: stored price paths of
        finished candidates older than `path_keep_days` (their replay result stays on the
        outcome row), repeat rows (not a first sighting, not a buy) older than 90 days and
        overflow counters older than 90 days. First sightings, buys and their outcomes are the
        lanes' record and are kept.

        The rows to go are found by reading first (in WAL mode a reader never holds up a
        writer), then deleted by id in small batches, each statement re-checking the
        conditions and followed by `pause` seconds: a write from the trading side waits for
        one short batch at most, and a day with nothing to delete takes no write lock at all.
        The tracker runs it in a thread, on a connection of its own (prune_file)."""
        path_cut = now - float(self.j["path_keep_days"]) * 86400
        old = now - REPEAT_KEEP_DAYS * 86400
        finished = ("SELECT o.cand_id FROM outcomes o JOIN candidates c ON c.id = o.cand_id "
                    "WHERE o.status != 'open' AND c.ts < ?")
        paths = [r[0] for r in self.db.execute(
            finished + " AND EXISTS (SELECT 1 FROM cand_path p WHERE p.cand_id = o.cand_id)", (path_cut,))]
        repeats = [r[0] for r in self.db.execute(
            "SELECT id FROM candidates WHERE is_first = 0 AND decision != 'buy' AND ts < ?", (old,))]
        counters = [r[0] for r in self.db.execute(
            "SELECT key FROM jkv WHERE key LIKE 'overflow:%' AND key < ?", (f"overflow:{day_of(old)}",))]
        n = 0
        for i in range(0, len(paths), PRUNE_PATH_BATCH):
            ids = paths[i:i + PRUNE_PATH_BATCH]
            n += self.db.execute(f"DELETE FROM cand_path WHERE cand_id IN ({finished} AND o.cand_id IN "
                                 f"({','.join('?' * len(ids))}))", (path_cut, *ids)).rowcount
            time.sleep(pause)
        for i in range(0, len(repeats), PRUNE_BATCH):
            ids = repeats[i:i + PRUNE_BATCH]
            n += self.db.execute(f"DELETE FROM candidates WHERE id IN ({','.join('?' * len(ids))}) "
                                 "AND is_first = 0 AND decision != 'buy' AND ts < ?", (*ids, old)).rowcount
            time.sleep(pause)
        if counters:
            n += self.db.execute("DELETE FROM jkv WHERE key LIKE 'overflow:%' AND key < ?",
                                 (f"overflow:{day_of(old)}",)).rowcount
        return n

    # ── reading ──────────────────────────────────────────────
    def seen(self, lane: str, mint: str, since: float) -> bool:
        """Has this lane recorded this coin at or after `since`? (one index lookup)"""
        return self.db.execute("SELECT 1 FROM candidates WHERE mint = ? AND lane = ? AND ts >= ? LIMIT 1",
                               (mint, lane, since)).fetchone() is not None

    def due(self, now: float, limit: int) -> list:
        """Followed candidates whose next price mark is due, youngest first. Each row is its
        outcome plus what the tracker needs from the candidate (mint, ts, lane, decision, vetted,
        price, trip_pct) and from its stored path (n_path points, the last one's path_mult)."""
        return list(self.db.execute(
            "SELECT o.*, c.mint, c.ts, c.lane, c.decision, c.vetted, c.price, c.trip_pct, "
            "(SELECT COUNT(*) FROM cand_path p WHERE p.cand_id = o.cand_id) AS n_path, "
            "(SELECT p.mult FROM cand_path p WHERE p.cand_id = o.cand_id ORDER BY p.t_s DESC LIMIT 1) AS path_mult "
            "FROM (SELECT cand_id FROM outcomes WHERE status IN ('open', 'dead') AND next_due <= ? "
            "      ORDER BY cand_id DESC LIMIT ?) d "
            "JOIN outcomes o ON o.cand_id = d.cand_id JOIN candidates c ON c.id = o.cand_id "
            "ORDER BY o.cand_id DESC", (now, int(limit))))

    def path(self, cand_id: int) -> list[tuple[float, float]]:
        """The stored price path: [(seconds since the row, multiple of its reference price)]."""
        return [(float(r[0]), r[1]) for r in self.db.execute(
            "SELECT t_s, mult FROM cand_path WHERE cand_id = ? ORDER BY t_s", (cand_id,))]

    def rows(self, lane: str | None, since: float, until: float | None = None) -> list:
        """Candidates with their outcome columns (empty for untracked rows), oldest first.
        A wide read: for the command line, or a thread with a journal object of its own."""
        where, args = ["c.ts >= ?"], [since]
        if lane is not None:
            where.insert(0, "c.lane = ?")
            args.insert(0, lane)
        if until is not None:
            where.append("c.ts < ?")
            args.append(until)
        return list(self.db.execute(
            "SELECT c.*, o.* FROM candidates c LEFT JOIN outcomes o ON o.cand_id = c.id "
            f"WHERE {' AND '.join(where)} ORDER BY c.ts, c.id", args))

    def counts(self, lane: str) -> tuple[int, int]:
        """(would-buy first sightings of the current rules version, distinct days they fell on)."""
        r = self.db.execute(
            "SELECT COUNT(*), COUNT(DISTINCT day) FROM candidates WHERE lane = ? AND is_first = 1 "
            "AND rules = ? AND decision IN ('buy', 'shadow')", (lane, self.rules(lane))).fetchone()
        return int(r[0]), int(r[1])

    # ── small key-value notes (overflow counters, gaps) ──────
    def get(self, key, default=None):
        r = self.db.execute("SELECT value FROM jkv WHERE key = ?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def put(self, key, value) -> None:
        self.db.execute("INSERT INTO jkv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(value)))


def prune_file(file, cfg: dict | None, now: float) -> int:
    """CandidateJournal.prune on a connection of its own, for a thread: the outcome tracker runs
    the daily prune this way, so the event loop never waits for it (the digest reads the same way)."""
    cj = CandidateJournal(file, cfg)
    try:
        return cj.prune(now, PRUNE_PAUSE_S)
    finally:
        cj.close()
