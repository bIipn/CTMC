"""Bankroll: how much may go into one coin, and which money the bot may not touch.

  cap      one coin may hold at most `bankroll.max_position_pct` of the tradable bankroll,
           counted after every size multiplier (and at most `max_position_usd` when that
           dial is set)
  vault    half of every new high of banked profit is locked out of sizing. It is a ledger,
           not a transfer: the money stays in the account, the bot just stops sizing on it
  lanes    where a signal came from decides whether it trades (live), is only recorded
           (shadow) or is ignored (off). A discovery lane never trades real money.

Tradable bankroll: TE = banked - locked, where `banked` is cash plus every open position at
the lower of its cost or its market value. Every size, cap and reserve is measured on TE, so
neither an unrealised gain nor locked profit can inflate the next order.

Everything here is synchronous arithmetic plus one small database read. Nothing can be awaited,
so nothing on the buy path can ever wait on it.
"""
from __future__ import annotations

import contextlib
import copy
import math
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from ctmc.config import DEFAULTS

DISCOVERY_DEFAULT = {"mode": "shadow", "discovery": True, "risk_per_trade_pct": 2,
                     "max_position_pct": 4, "max_buys_per_day": 2}
_LANES = {name: sec for name, sec in DEFAULTS["lanes"].items() if isinstance(sec, dict) and "mode" in sec}
# The lanes that traded before lanes existed. Every other lane, listed or not, is a discovery
# lane - and a config file cannot turn a discovery lane into one of these.
ESTABLISHED = frozenset(name for name, sec in _LANES.items() if not sec.get("discovery"))
VAULT_SLACK_USD = 0.01            # cash may sit this far under the locked amount (rounding) before buys stop
_NO_ROW = object()
# vault ledger entries in the owner's words
LEDGER_WORDS = {"sweep": "profit locked", "moved": "moved out", "release_request": "release asked",
                "release": "unlocked", "cancel": "release cancelled"}

# Why an order was refused: stable code -> plain English for the log.
REASONS = {
    "size.vault_unreadable": "vault record unreadable — not buying until it is fixed (python -m ctmc vault status)",
    "size.vault_short": "cash is below the locked vault amount — if you moved locked money out, stop the bot, "
                        "run: python -m ctmc vault moved USD (add --live for the real-money account), then start it",
    "size.slots": "all position slots full",
    "size.no_cash": "no free cash outside the reserve",
    "budget.discovery": "the discovery lanes already hold their share of positions",
    "budget.reserved": "the last free slot is kept for a celebrity post",
    "budget.day": "this lane has reached its buys for today",
}


def _num(x, default: float = 0.0) -> float:
    """A finite number, or `default` for anything else (None, text, NaN, infinity)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def loss_limit_pct(cfg) -> tuple[float, str | None]:
    """`bankroll.daily_loss_limit_pct` read strictly: (percent, warning or None). A number (text such
    as "5" too) above 0 and up to 100 is used. Above 100: 15. Anything else: 0, which stops new buys
    until it is fixed - a bad setting may only make the limit stricter."""
    try:
        raw = cfg["bankroll"].get("daily_loss_limit_pct", 15)
    except (KeyError, TypeError, AttributeError):
        raw = 15
    v = math.nan if isinstance(raw, bool) else _num(raw, math.nan)
    if 0 < v <= 100:
        return v, None
    if v > 100:
        return 15.0, f"bankroll.daily_loss_limit_pct = {raw!r} is above 100 — using 15"
    return 0.0, (f"bankroll.daily_loss_limit_pct = {raw!r} is not a percentage above 0 — no new buys until "
                 "it is fixed")


def _settings(section: str, given) -> tuple[dict, list[str]]:
    """DEFAULTS[section] with `given` laid over it. A value that is not a finite number where the
    default is one falls back to the default (never to 0) and is named in a warning; None means
    "not set" and takes the default quietly."""
    out, warnings = dict(DEFAULTS[section]), []
    for key, value in (given if isinstance(given, dict) else {}).items():
        default = DEFAULTS[section].get(key)
        if value is None and key in DEFAULTS[section]:
            continue
        number = isinstance(default, (int, float)) and not isinstance(default, bool)
        if number and (isinstance(value, bool) or math.isnan(_num(value, math.nan))):
            warnings.append(f"{section}.{key} in config.yaml is not a number ({value!r}) - using {default:g}")
            continue
        out[key] = value if not number or isinstance(value, (int, float)) else _num(value)   # "50" -> 50.0
    return out, warnings


def _amount(usd) -> float:
    v = _num(usd)
    if v <= 0:
        raise ValueError("the amount must be a number above zero")
    return v


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


HEARTBEAT_KEY = "live_heartbeat"     # a running live bot checks in here every equity tick


def beat(store, cfg=None, stop: bool = False) -> None:
    """A running live bot says so (start-up, then every equity tick); stop=True says it has ended.
    `vault moved --live` refuses while this is fresh. Never raises."""
    every = _num(((cfg or {}).get("monitor") or {}).get("equity_snapshot_seconds"), 60.0) or 60.0
    with contextlib.suppress(Exception):
        store.put(HEARTBEAT_KEY, {"ts": 0.0 if stop else time.time(), "every": every})


def live_bot_seen(store, now: float | None = None) -> tuple[float, float] | None:
    """(seconds since a live bot last checked in, seconds until that goes stale), or None when no
    live bot has checked in within three of its ticks (at least 3 minutes)."""
    try:
        row = store.get(HEARTBEAT_KEY, None)
        ts, every = _num(row.get("ts")), _num(row.get("every"), 60.0)
    except (AttributeError, TypeError, ValueError, sqlite3.Error):
        return None                                        # unreadable: a running bot rewrites it every tick
    stale = max(180.0, 3 * every)
    age = (time.time() if now is None else now) - ts
    if ts <= 0 or not 0 <= age < stale:
        return None
    return age, stale - age


def lane_of(signal: str, tier: str = "celebrity") -> str:
    """The lane a signal belongs to. Anything the bot cannot place is `other` (record only)."""
    s = signal if isinstance(signal, str) else ""
    if s == "manual":
        return "manual"
    if len(s) > 1 and s.startswith("@"):
        return tier if tier in ("celebrity", "caller") else "other"
    for prefix in ("narrative", "wallet", "dip"):
        if s.startswith(prefix + ":"):
            return prefix
    return {"kol-cluster": "cluster", "trend": "trend", "established": "established"}.get(s, "other")


@dataclass
class Allow:
    """Answer to "may this order go ahead, and how big?"."""

    ok: bool
    size: float               # dollars the order may spend (0.0 when refused)
    ceiling: float            # the most this coin may take right now: cap, caution limit and reserve together
    reason: str = ""          # refusal code (a key of REASONS), "" when ok
    would_fit: bool = True    # False when a slot rule stands in the way (a shadow look is not refused for it)


class VaultError(Exception):
    """The vault record cannot be read or written. Callers fail closed: no buys until it is fixed."""


class Vault:
    """Profit lock. One row, kv["vault"] = {locked, hwm, pending: [{usd, at}], sweeps}.

    `hwm` is the highest banked profit seen so far. It moves only on the bot's own trade results,
    so a deposit, a withdrawal, an unrealised gain or a climb back to an old level never locks
    anything. Every change is one all-or-nothing step that reads the row afresh, writes it and adds
    a ledger line; nothing is kept between calls, so the command line and a running bot cannot
    overwrite each other. `cfg` is the whole config (or just its vault section).
    """

    KEY = "vault"

    def __init__(self, store, cfg: dict, clock=time.time) -> None:      # store None -> in-memory, tests only
        own = cfg.get("vault") if isinstance(cfg.get("vault"), dict) else cfg
        self.cfg, self.warnings = _settings("vault", {k: own.get(k) for k in DEFAULTS["vault"]})
        self.store, self.clock = store, clock
        self.persistent = store is not None
        self._mem: dict | None = None                   # the row and ...
        self._mem_ledger: list[tuple] = []              # ... the ledger when there is no store

    @property
    def enabled(self) -> bool:
        return bool(self.cfg["enabled"])

    # ── reading ──────────────────────────────────────────────
    def state(self, pnl: float = 0.0) -> dict:
        """The vault as it stands: {locked, hwm, pending, sweeps}.

        Creates the row on first use with nothing locked and the high-water mark at `pnl` (never
        below zero), so profit made before the vault existed is not locked afterwards. Releases
        that have come due are applied here. Raises VaultError when the record is unreadable.
        """
        row = self._read()
        if row is None and not self.enabled:
            return {"locked": 0.0, "hwm": 0.0, "pending": [], "sweeps": 0}
        if row is None or any(p["at"] <= self.clock() for p in row["pending"]):
            row, _ = self._step(pnl=pnl)
        return row

    def ensure(self, pnl: float) -> None:
        """Create the row now if there is none (at start-up, with the profit banked so far)."""
        self.state(pnl)

    def moved_total(self) -> float:
        """Every dollar reported moved out of the trading wallet so far (`vault moved`). A live bot
        notes it right after its start-up wallet read and stops buying if it rises while it runs.
        Reads only (never creates the row); raises VaultError when the record is unreadable."""
        row = self._read()
        return 0.0 if row is None else row.get("moved", 0.0)

    def ledger(self, limit: int = 10) -> list[dict]:
        """The latest ledger lines, oldest first: {ts, kind, usd, locked_after, hwm_after, note}."""
        cols = ("ts", "kind", "usd", "locked_after", "hwm_after", "note")
        try:
            rows = self._mem_ledger[-limit:] if self.store is None else list(self.store.db.execute(
                f"SELECT {', '.join(cols)} FROM vault_ledger ORDER BY rowid DESC LIMIT ?", (limit,)))[::-1]
        except sqlite3.Error as exc:
            raise VaultError(f"the vault ledger cannot be read ({exc})") from exc
        return [dict(zip(cols, r)) for r in rows]

    # ── changes ──────────────────────────────────────────────
    def sweep(self, pnl: float, free_cash: float) -> float:
        """Lock `sweep_pct` of the step when banked profit `pnl` stands above its old high.

        Returns the dollars newly locked (0.0 when none). A step worth less than `min_sweep_usd`
        waits for the next sell. Never more than `free_cash` is locked. Never raises: a sell must
        not fail because of the vault, and an unreadable vault already stops every buy.
        """
        pnl, free_cash = _num(pnl, math.nan), _num(free_cash, math.nan)
        if not self.enabled:
            self._follow(pnl)                      # a record kept with the vault off tracks the high
            return 0.0
        if math.isnan(pnl) or math.isnan(free_cash):
            return 0.0
        free_cash = max(0.0, free_cash)
        share_pct = min(100.0, max(0.0, _num(self.cfg["sweep_pct"])))

        def change(row: dict, line) -> float:
            share = (pnl - row["hwm"]) * share_pct / 100
            if share <= 0 or share < _num(self.cfg["min_sweep_usd"]):
                return 0.0
            lock = min(share, free_cash)
            row["locked"] += lock
            row["hwm"] = pnl
            row["sweeps"] += 1 if lock > 0 else 0
            line("sweep", lock, f"new profit high ${pnl:,.2f}" + ("" if lock >= share else " (free cash was short)"))
            return lock

        try:
            return self._step(change, pnl=pnl)[1]
        except VaultError:
            return 0.0

    def _follow(self, pnl: float) -> None:
        """Vault off but a record exists (made by `vault moved`): raise its high-water mark with the
        profit and lock nothing, so switching the vault on later never locks profit made while it
        was off. Never raises."""
        if not math.isfinite(pnl):
            return

        def change(row: dict, line) -> None:
            row["hwm"] = max(row["hwm"], pnl)

        with contextlib.suppress(VaultError):
            self._step(change)

    def moved(self, usd: float, pnl: float | None = None) -> float:
        """The owner took money out of the trading wallet. Returns how much of `usd` was locked
        (and is now off the books); cash fell by the same amount, so the tradable bankroll is
        unchanged. All of `usd` counts in the moved-out total, locked or not. With `pnl` (the
        profit banked so far) the row is created if there is none yet - even with the vault
        switched off, since a live bot reads the moved-out total from it."""
        usd = _amount(usd)

        def change(row: dict, line) -> float:
            took = min(usd, row["locked"])
            row["locked"] -= took
            row["moved"] = row.get("moved", 0.0) + usd     # all of it left the wallet, locked or not
            line("moved", took, "" if took >= usd else f"${usd:,.2f} was reported")
            return took

        return self._step(change, pnl=None if pnl is None else _num(pnl))[1] or 0.0

    def release(self, usd: float) -> float:
        """Ask to unlock `usd` (at most what is locked and not already waiting). It only takes
        effect `release_delay_hours` later. Returns that time."""
        usd = _amount(usd)

        def change(row: dict, line) -> float:
            take = min(usd, row["locked"] - sum(p["usd"] for p in row["pending"]))
            if take <= 0:
                raise ValueError("nothing is locked that is not already waiting to unlock")
            at = self.clock() + max(0.0, _num(self.cfg["release_delay_hours"])) * 3600
            row["pending"].append({"usd": take, "at": at})
            line("release_request", take, f"unlocks {_when(at)}")
            return at

        at = self._step(change)[1]
        if at is None:
            raise ValueError("nothing is locked")
        return at

    def cancel(self) -> int:
        """Drop every release that is still waiting. Returns how many there were."""
        def change(row: dict, line) -> int:
            n, total = len(row["pending"]), sum(p["usd"] for p in row["pending"])
            if n:
                row["pending"] = []
                line("cancel", total, f"{n} request(s)")
            return n

        return self._step(change)[1] or 0

    # ── the row ──────────────────────────────────────────────
    def _read(self) -> dict | None:
        """The stored row, checked. None when there is none yet."""
        try:
            row = copy.deepcopy(self._mem) if self.store is None else self.store.get(self.KEY, _NO_ROW)
        except sqlite3.Error as exc:
            raise VaultError(f"the vault record cannot be read ({exc})") from exc
        except (ValueError, TypeError) as exc:
            raise VaultError("the vault record is damaged (not readable)") from exc
        if row is _NO_ROW or (row is None and self.store is None):
            return None
        try:
            out = {"locked": float(row["locked"]), "hwm": float(row["hwm"]),
                   "pending": [{"usd": float(p["usd"]), "at": float(p["at"])} for p in row.get("pending") or []],
                   "sweeps": int(row.get("sweeps") or 0)}
            if row.get("moved") is not None:                 # only once something was moved out
                out["moved"] = float(row["moved"])
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise VaultError("the vault record is damaged (a value is missing or not a number)") from exc
        numbers = [out["locked"], out["hwm"], out.get("moved", 0.0), *(v for p in out["pending"] for v in p.values())]
        if not all(math.isfinite(n) for n in numbers) or out["locked"] < 0 or out["hwm"] < 0 \
                or out.get("moved", 0.0) < 0 or any(p["usd"] <= 0 for p in out["pending"]):
            raise VaultError("the vault record is damaged (a value is out of range)")
        return out

    def _step(self, change=None, pnl: float | None = None) -> tuple[dict | None, object]:
        """Read the row afresh, apply due releases and `change`, write row and ledger - all or
        nothing. Returns (row, what `change` returned). With no row yet: created when `pnl` is
        given, else nothing happens and (None, None) comes back."""
        now, lines = self.clock(), []
        try:
            with self._txn():
                row = self._read()
                if row is None and pnl is None:
                    return None, None
                before = copy.deepcopy(row)
                row = row or {"locked": 0.0, "hwm": max(0.0, _num(pnl)), "pending": [], "sweeps": 0}

                def line(kind: str, usd: float, note: str = "") -> None:
                    lines.append((now, kind, usd, row["locked"], row["hwm"], note))

                for p in sorted((p for p in row["pending"] if p["at"] <= now), key=lambda p: p["at"]):
                    took = min(p["usd"], row["locked"])          # a release whose time has come
                    row["locked"] -= took
                    row["pending"].remove(p)
                    line("release", took)
                result = change(row, line) if change else None
                if row != before:
                    self._write(row, lines)
                return row, result
        except sqlite3.Error as exc:                             # locked database, closed file, ...
            raise VaultError(f"the vault record could not be written ({exc})") from exc

    def _write(self, row: dict, lines: list[tuple]) -> None:
        if self.store is None:
            self._mem = copy.deepcopy(row)
            self._mem_ledger += lines
            return
        self.store.put(self.KEY, row)
        self.store.db.executemany("INSERT INTO vault_ledger (ts, kind, usd, locked_after, hwm_after, note) "
                                  "VALUES (?,?,?,?,?,?)", lines)

    @contextlib.contextmanager
    def _txn(self):
        if self.store is None:
            yield
        else:
            with self.store.txn():
                yield


class Bankroll:
    """Position cap, reserve, slots, lane modes and the quote size - one answer per order.

    `cfg` is the whole config. Without a store the vault lives in memory (tests only):
    `persistent` is False and the runner refuses to start that way.
    """

    def __init__(self, cfg: dict, store=None, live: bool = False, clock=time.time) -> None:
        self.cfg, self.live, self.clock = cfg, bool(live), clock
        self.vault = Vault(store, cfg, clock)
        self.persistent = self.vault.persistent
        self._buys: dict[str, tuple[int, int]] = {}      # lane -> (UTC day, buys that day)

    # ── config ───────────────────────────────────────────────
    def _b(self) -> dict:
        return self._settings()[0]

    def _settings(self) -> tuple[dict, list[str]]:
        """The bankroll section with the defaults under it, and what had to be replaced. A reserve
        that is not a number keeps the whole bankroll back (no buys) rather than none of it."""
        b, warnings = _settings("bankroll", self.cfg.get("bankroll") or {})
        if "reserve_pct" in b and (isinstance(b["reserve_pct"], bool) or math.isnan(_num(b["reserve_pct"], math.nan))):
            warnings.append(f"bankroll.reserve_pct in config.yaml is not a number ({b['reserve_pct']!r}) - "
                            "the whole bankroll is kept in reserve, so nothing is bought until it is fixed")
            b["reserve_pct"] = 100.0
        return b, warnings

    def _lanes(self) -> dict:
        return {**DEFAULTS["lanes"], **(self.cfg.get("lanes") or {})}

    def lane_cfg(self, lane: str) -> dict:
        """The lane's settings with `discovery` always present. A discovery lane (every lane that
        is not one of ESTABLISHED, known or not) gets its missing keys from DISCOVERY_DEFAULT."""
        lane = lane if isinstance(lane, str) else ""
        setting = lane in DEFAULTS["lanes"] and lane not in _LANES       # `budget`, `promotion`, the plain numbers
        own = None if setting else (self.cfg.get("lanes") or {}).get(lane)
        c = {**_LANES.get(lane, {}), **(own if isinstance(own, dict) else {})}
        if lane in ESTABLISHED and not c.get("discovery"):
            return {**c, "discovery": False}
        return {**DISCOVERY_DEFAULT, **{k: v for k, v in c.items() if v is not None}, "discovery": True}

    def mode(self, lane: str) -> str:
        """live | shadow | off. A dictionary lookup, no I/O. A discovery lane is live only on paper
        and only with `mode: live` plus `force_live: true`; with real money it is always shadow."""
        c = self.lane_cfg(lane)
        if lane == "migration":
            return "off" if c.get("mode") == "off" else "shadow"
        if lane == "manual" and self.live:
            return "off"
        if c.get("mode") == "off":
            return "off"
        if not c["discovery"]:
            return "live" if c.get("mode") == "live" else "shadow"
        if c.get("mode") == "live" and c.get("force_live") is True and not self.live:
            return "live"
        return "shadow"

    def risk_pct(self, lane: str, profile_risk: float | None = None) -> float:
        """Percent of the tradable bankroll a base order risks: a discovery lane's own number,
        else the profile's when given, else `bankroll.risk_per_trade_pct`."""
        c = self.lane_cfg(lane)
        if c["discovery"]:
            return max(0.0, _num(c["risk_per_trade_pct"]))
        return max(0.0, _num(self._b()["risk_per_trade_pct"] if profile_risk is None else profile_risk))

    def _cap(self, lane: str, te: float) -> float:
        """Most dollars one coin of this lane may hold: the percent cap (a discovery lane's own,
        never above the general one) and the absolute dial."""
        b, c = self._b(), self.lane_cfg(lane)
        pct = _num(b["max_position_pct"])
        if c["discovery"]:
            pct = min(pct, _num(c["max_position_pct"]))
        cap, dial = te * max(0.0, pct) / 100, _num(b["max_position_usd"])
        return min(cap, dial) if dial > 0 else cap

    def _caution_pct(self) -> float:
        return max(0.0, _num({**DEFAULTS["hackguard"], **(self.cfg.get("hackguard") or {})}["caution_max_pct"]))

    # ── money ────────────────────────────────────────────────
    def te(self, cash: float, banked: float) -> float:
        """Tradable bankroll: banked minus what the vault holds. 0.0 while the vault is unreadable.
        (`cash` is not needed for this sum; every money method takes the same two numbers.)"""
        try:
            return max(0.0, _num(banked) - self.vault.state()["locked"])
        except VaultError:
            return 0.0

    def quote_size(self, lane: str, cash: float, banked: float) -> float:
        """Dollars to quote the buy-then-sell cost at: the lane's base order (for the old lanes the
        largest base risk of any profile), inside the cap, never under `checks.round_trip_usd`.
        The order may later be smaller than this, never larger."""
        te, c = self.te(cash, banked), self.lane_cfg(lane)
        if c["discovery"]:
            risk = self.risk_pct(lane)
        else:
            profiles = [p for p in (self.cfg.get("profiles") or {}).values() if isinstance(p, dict)]
            risk = max([self.risk_pct(lane)] + [_num(p.get("risk_per_trade_pct")) for p in profiles])
        floor = _num((self.cfg.get("checks") or {}).get("round_trip_usd"), 50.0)
        return max(floor, min(te * risk / 100, self._cap(lane, te)))

    def allow(self, *, lane: str, mint: str, want_usd: float, cash: float, banked: float,
              open_positions: dict[str, tuple[float, str]], caution: bool = False,
              shadow: bool = False) -> Allow:
        """May `want_usd` go into `mint`? `open_positions` is mint -> (cost USD, lane).

        In order, first refusal wins: vault unreadable or short; the cap (minus what this coin
        already holds; the caution limit for a possibly hacked account); the reserve; slots;
        the smallest order. `shadow=True` is the same sum for a record-only look: it is not
        refused for slots (`would_fit` says whether it would have got one). Nothing is consumed.
        """
        b, cash = self._b(), _num(cash)
        try:
            locked = self.vault.state()["locked"]
        except VaultError:
            return Allow(False, 0.0, 0.0, "size.vault_unreadable")
        if cash < locked - VAULT_SLACK_USD:               # locked money left the wallet unannounced
            return Allow(False, 0.0, 0.0, "size.vault_short")
        te = max(0.0, _num(banked) - locked)
        cap = self._cap(lane, te) - _num((open_positions.get(mint) or (0.0, ""))[0])
        if "max_committed_pct" in b:
            used = sum(cost for cost, _ in open_positions.values())
            cap = min(cap, te * _num(b["max_committed_pct"]) / 100 - used)
            if cap <= 0:
                return Allow(False, 0.0, 0.0, "size.exposure")
        if caution:
            cap = min(cap, te * self._caution_pct() / 100)
        ceiling = max(0.0, min(cap, max(0.0, cash - locked) - te * _num(b["reserve_pct"]) / 100))
        blocked = self._slot_rule(lane, open_positions)
        if blocked and not shadow:
            return Allow(False, 0.0, ceiling, blocked, would_fit=False)
        size = min(_num(want_usd), ceiling)
        if size <= 0 or size < _num(b["min_order_usd"]):
            return Allow(False, 0.0, ceiling, "size.no_cash", would_fit=not blocked)
        return Allow(True, size, ceiling, "", would_fit=not blocked)

    def _slot_rule(self, lane: str, open_positions: dict[str, tuple[float, str]]) -> str:
        """The slot rule that stands in the way, or "". Discovery lanes share `discovery_slots`,
        never take the slot(s) kept for a celebrity post and stop at their buys per day."""
        b, lanes, c = self._b(), self._lanes(), self.lane_cfg(lane)
        free = int(_num(b["max_open_positions"])) - len(open_positions)
        if free <= 0:
            return "size.slots"
        if not c["discovery"]:
            return ""
        held = sum(1 for _, held_lane in open_positions.values() if held_lane and self.lane_cfg(held_lane)["discovery"])
        if held >= int(_num(lanes["discovery_slots"])):
            return "budget.discovery"
        if free < int(_num(lanes["reserved_for_celebrity"])) + 1:
            return "budget.reserved"
        day, buys = self._buys.get(lane, (self._day(), 0))
        if day == self._day() and buys >= int(_num(c["max_buys_per_day"])):
            return "budget.day"
        return ""

    def _day(self) -> int:
        return int(self.clock() // 86400)                 # UTC day number

    def note_buy(self, lane: str) -> None:
        """Count one filled buy for the lane's buys-per-day limit (kept in memory, per UTC day)."""
        day, buys = self._buys.get(lane, (self._day(), 0))
        self._buys[lane] = (self._day(), buys + 1 if day == self._day() else 1)

    # ── words for the owner ──────────────────────────────────
    def viability(self) -> list[str]:
        """Start-up warnings. A money setting that is not a number (the default is used instead).
        A first coin post from an account is bought at the small caution size; when fees make an
        order that small pointless, such posts can never be bought."""
        bad = self._settings()[1] + self.vault.warnings
        limit_warning = loss_limit_pct(self.cfg)[1]
        if limit_warning:
            bad = bad + [limit_warning]
        c, ex, b = self.cfg.get("checks") or {}, self.cfg.get("execution") or {}, self._b()
        fixed = _num(ex.get("network_fee_usd"), 0.20) * _num(c.get("expected_transactions"), 4)
        limit_pct = _num(c.get("max_total_cost_pct"), 8)
        room = (limit_pct - _num(c.get("assumed_round_trip_pct"), 3)) / 100
        need = max(_num(b["min_order_usd"]), fixed / room if room > 0 else math.inf)
        start = _num(b.get("starting_usd"))
        pct = self._caution_pct()
        ceiling = min(self._cap("celebrity", start), start * pct / 100)
        if need <= ceiling:
            return bad
        return bad + [f"First coin posts cannot be bought at this bankroll: such an order may be at most ${ceiling:,.2f} "
                f"({pct:g}% of ${start:,.0f}, the hack-caution limit), but fees need at least ${need:,.2f} "
                f"to stay under the {limit_pct:g}% cost limit."]

    def status_lines(self, cash: float, banked: float) -> list[str]:
        """Plain lines for the phone: what is locked, what is tradable, the cap per coin."""
        flag = " --live" if self.live else ""
        try:
            st = self.vault.state()
        except VaultError:
            return [f"Vault: record unreadable · buys are stopped until it is fixed (python -m ctmc vault status{flag})"]
        te = max(0.0, _num(banked) - st["locked"])
        lines = [f"Vault: locked ${st['locked']:,.2f} · tradable ${te:,.2f} · cap per coin ${self._cap('celebrity', te):,.2f}"]
        if _num(cash) < st["locked"] - VAULT_SLACK_USD:
            lines.append(f"Vault: cash is below the locked amount · buys are stopped. If you moved locked money out, "
                         f"stop the bot, run: python -m ctmc vault moved USD{flag}, then start it")
        lines += [f"Vault: ${p['usd']:,.2f} unlocks {_when(p['at'])}" for p in st["pending"]]
        if not self.vault.enabled:
            lines.append("Vault: switched off in config.yaml · no new profit is locked")
        return lines


def cmd_vault(cfg, args, con) -> None:
    """python -m ctmc vault [status | release USD | cancel | moved USD] [--live]. No network."""
    from rich.markup import escape

    from ctmc.storage import Store
    live = bool(getattr(args, "live", False))
    action, usd, flag = getattr(args, "action", None) or "status", getattr(args, "usd", None), " --live" if live else ""
    store = Store.for_mode("live" if live else "paper")
    vault = Vault(store, cfg)
    try:
        if action in ("release", "moved") and usd is None:
            raise ValueError(f"give the amount in dollars: python -m ctmc vault {action} USD{flag}")
        if action == "release":
            at = vault.release(usd)
            left = vault.state()["locked"]                 # a release due already (delay 0) is applied here
            queued = next((e["usd"] for e in reversed(vault.ledger(5)) if e["kind"] == "release_request"), _amount(usd))
            if at <= vault.clock():
                con.print(f"[bold green]✔ released ${queued:,.2f} now[/] (the release delay is 0 h). "
                          f"Locked now: ${left:,.2f}.")
            else:
                con.print(f"[bold green]✔ release of ${queued:,.2f} noted.[/] It unlocks on [bold]{_when(at)}[/]")
                con.print(f"  ({vault.cfg['release_delay_hours']:g} h from now) and stays locked until then.")
            if queued < _amount(usd):
                con.print(f"  Only ${queued:,.2f} is locked and not already waiting, so that is the amount.")
            if at > vault.clock():
                con.print(f"  Changed your mind: python -m ctmc vault cancel{flag}")
        elif action == "cancel":
            n = vault.cancel()
            con.print(f"[bold green]✔ cancelled {n} waiting release(s).[/] That money stays locked." if n
                      else "No release was waiting. Nothing changed.")
        elif action == "moved":
            seen = live_bot_seen(store) if live else None
            if seen is not None:
                raise ValueError(
                    f"a live bot is running (it checked in {seen[0]:.0f} s ago). It reads the wallet only at "
                    "start-up, so it would go on counting money that has left. Stop the bot, run this again, then "
                    f"start it. If the bot is not running (it stopped without saying so), this clears in "
                    f"{seen[1]:.0f} s.")
            row = vault._read()                            # reading only: no record is created here
            if not live and (row is None or row["locked"] <= 0):
                con.print("Nothing was locked, so nothing changed.")
                return
            try:
                pnl = store.closed_pnl()                   # to create the record if there is none yet
            except sqlite3.Error as exc:
                raise VaultError(f"the trade record cannot be read ({exc})") from exc
            took = vault.moved(usd, pnl=pnl)
            left = vault.state()["locked"]
            if took <= 0:
                con.print(f"[bold green]✔ noted: ${_amount(usd):,.2f} left the trading wallet.[/] Nothing was "
                          "locked, so it came out of the money the bot trades with.")
                con.print("  Start the bot now: it reads the wallet at start-up, so it counts only what is left.")
            else:
                con.print(f"[bold green]✔ noted: ${took:,.2f} of locked money has left the trading wallet.[/]")
                con.print(f"  Locked now: ${left:,.2f}.")
                if took < _amount(usd):
                    con.print(f"  Only ${took:,.2f} was locked. The other ${_amount(usd) - took:,.2f} came out of")
                    con.print("  the money the bot trades with.")
                if live:
                    con.print("  Start the bot now: it reads the wallet at start-up, so it counts only what is left.")
        else:
            _print_status(con, vault, store, live)
    except ValueError as exc:
        con.print(f"[bold red]vault:[/] {escape(str(exc))}")
        raise SystemExit(1) from exc
    except VaultError as exc:
        con.print(f"[bold red]vault:[/] {escape(str(exc))}")
        con.print("  Nothing was changed. The bot does not buy while the record is unreadable.")
        raise SystemExit(1) from exc


def _print_status(con, vault: Vault, store, live: bool) -> None:
    from rich.markup import escape

    banked = store.closed_pnl()
    st = vault.state(banked)
    flag, v = " --live" if live else "", vault.cfg
    con.print(f"[bold bright_cyan]VAULT[/] · {'real money' if live else 'paper money'} · {store.path}")
    rows = [("locked now", f"${st['locked']:,.2f}", "kept out of every order size"),
            ("profit high-water mark", f"${st['hwm']:,.2f}", "profit must pass this to lock more"),
            ("profit banked so far", f"${banked:,.2f}", "closed trades only"),
            ("times profit was locked", f"{st['sweeps']}", "")]
    rows += [("waiting to unlock", f"${p['usd']:,.2f}", f"on {_when(p['at'])}") for p in st["pending"]] \
        or [("waiting to unlock", "nothing", "")]
    for name, value, note in rows:
        con.print(f"  {name:<26}{value:>12}" + (f"   [grey62]{note}[/]" if note else ""))
    for warning in vault.warnings:
        con.print(f"  warning: {escape(warning)}", style="yellow")
    if vault.enabled:
        con.print(f"  rule: {v['sweep_pct']:g}% of each new profit high is locked; steps under "
                  f"${_num(v['min_sweep_usd']):,.0f} wait.", style="grey62")
    else:
        con.print("  The vault is switched off in config.yaml: no new profit is locked.", style="yellow")
    con.print(f"  A release takes effect {v['release_delay_hours']:g} h after you ask for it.", style="grey62")
    if live:
        con.print("  The bot never moves money. To take locked money out: stop the bot, move it out of", style="grey62")
        con.print(f"  the trading wallet, run: python -m ctmc vault moved USD{flag}, then start the bot.",
                  style="grey62")
    recent = vault.ledger(5)
    if recent:
        con.print("  latest entries", style="grey62")
        for e in recent:
            con.print(f"    {_when(e['ts'])}  {LEDGER_WORDS.get(e['kind'], e['kind']):<18}"
                      f"{'$' + format(e['usd'], ',.2f'):>12}   locked after ${e['locked_after']:,.2f}", style="grey62")
