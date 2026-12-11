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
    "size.vault_short": "cash is below the locked vault amount — if you moved locked money out, run: "
                        "python -m ctmc vault moved USD (add --live for the real-money account)",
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


def _amount(usd) -> float:
    v = _num(usd)
    if v <= 0:
        raise ValueError("the amount must be a number above zero")
    return v


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def lane_of(signal: str, tier: str = "celebrity") -> str:
    """The lane a signal belongs to. Anything the bot cannot place is `other` (record only)."""
    s = signal if isinstance(signal, str) else ""
    if len(s) > 1 and s.startswith("@"):
        return tier if tier in ("celebrity", "caller") else "other"
    for prefix in ("narrative", "wallet", "dip"):
        if s.startswith(prefix + ":"):
            return prefix
    return {"kol-cluster": "cluster", "trend": "trend"}.get(s, "other")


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
        self.cfg = {**DEFAULTS["vault"], **{k: own[k] for k in DEFAULTS["vault"] if own.get(k) is not None}}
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
        if not self.enabled or math.isnan(pnl) or math.isnan(free_cash):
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

    def moved(self, usd: float) -> float:
        """The owner took locked money out of the trading wallet. Returns how much of `usd` was
        locked (and is now off the books); cash fell by the same amount, so the tradable bankroll
        is unchanged."""
        usd = _amount(usd)

        def change(row: dict, line) -> float:
            took = min(usd, row["locked"])
            row["locked"] -= took
            line("moved", took, "" if took >= usd else f"${usd:,.2f} was reported")
            return took

        return self._step(change)[1] or 0.0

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
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise VaultError("the vault record is damaged (a value is missing or not a number)") from exc
        numbers = [out["locked"], out["hwm"], *(v for p in out["pending"] for v in p.values())]
        if not all(math.isfinite(n) for n in numbers) or out["locked"] < 0 or out["hwm"] < 0 \
                or any(p["usd"] <= 0 for p in out["pending"]):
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
        return {**DEFAULTS["bankroll"], **(self.cfg.get("bankroll") or {})}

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
        """Start-up warnings. A first coin post from an account is bought at the small caution
        size; when fees make an order that small pointless, such posts can never be bought."""
        c, ex, b = self.cfg.get("checks") or {}, self.cfg.get("execution") or {}, self._b()
        fixed = _num(ex.get("network_fee_usd"), 0.20) * _num(c.get("expected_transactions"), 4)
        limit_pct = _num(c.get("max_total_cost_pct"), 8)
        room = (limit_pct - _num(c.get("assumed_round_trip_pct"), 3)) / 100
        need = max(_num(b["min_order_usd"]), fixed / room if room > 0 else math.inf)
        start = _num(b.get("starting_usd"))
        pct = self._caution_pct()
        ceiling = min(self._cap("celebrity", start), start * pct / 100)
        if need <= ceiling:
            return []
        return [f"First coin posts cannot be bought at this bankroll: such an order may be at most ${ceiling:,.2f} "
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
                         f"run: python -m ctmc vault moved USD{flag}")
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
            queued = vault.state()["pending"][-1]["usd"]
            con.print(f"[bold green]✔ release of ${queued:,.2f} noted.[/] It unlocks on [bold]{_when(at)}[/]")
            con.print(f"  ({vault.cfg['release_delay_hours']:g} h from now) and stays locked until then.")
            if queued < _amount(usd):
                con.print(f"  Only ${queued:,.2f} is locked and not already waiting, so that is the amount.")
            con.print(f"  Changed your mind: python -m ctmc vault cancel{flag}")
        elif action == "cancel":
            n = vault.cancel()
            con.print(f"[bold green]✔ cancelled {n} waiting release(s).[/] That money stays locked." if n
                      else "No release was waiting. Nothing changed.")
        elif action == "moved":
            took = vault.moved(usd)
            left = vault.state()["locked"]
            if took <= 0:
                con.print("Nothing was locked, so nothing changed.")
            else:
                con.print(f"[bold green]✔ noted: ${took:,.2f} of locked money has left the trading wallet.[/]")
                con.print(f"  Locked now: ${left:,.2f}.")
                if took < _amount(usd):
                    con.print(f"  Only ${took:,.2f} was locked. The other ${_amount(usd) - took:,.2f} came out of")
                    con.print("  the money the bot trades with.")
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
    if vault.enabled:
        con.print(f"  rule: {v['sweep_pct']:g}% of each new profit high is locked; steps under "
                  f"${_num(v['min_sweep_usd']):,.0f} wait.", style="grey62")
    else:
        con.print("  The vault is switched off in config.yaml: no new profit is locked.", style="yellow")
    con.print(f"  A release takes effect {v['release_delay_hours']:g} h after you ask for it.", style="grey62")
    if live:
        con.print("  The bot never moves money. After a lock, move that amount out of the", style="grey62")
        con.print(f"  trading wallet yourself, then run: python -m ctmc vault moved USD{flag}", style="grey62")
    recent = vault.ledger(5)
    if recent:
        con.print("  latest entries", style="grey62")
        for e in recent:
            con.print(f"    {_when(e['ts'])}  {LEDGER_WORDS.get(e['kind'], e['kind']):<18}"
                      f"{'$' + format(e['usd'], ',.2f'):>12}   locked after ${e['locked_after']:,.2f}", style="grey62")
