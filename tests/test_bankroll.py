"""Bankroll: the position cap, the profit vault and the lane modes.

All offline. Coins are made-up names ("MintAAA"), never real addresses; every dollar figure is invented.
"""
from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from ctmc import bankroll, config
from ctmc.__main__ import main
from ctmc.bankroll import DISCOVERY_DEFAULT, REASONS, Allow, Bankroll, Vault, VaultError, lane_of
from ctmc.storage import Store

ROOT = Path(__file__).parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
CFG = config.load(ROOT / "config.yaml")
OLD_LANES = ("celebrity", "caller", "narrative", "wallet", "dip")
HOUR, DAY = 3600.0, 86400.0
PAPER_LIVE = {"mode": "live", "force_live": True}          # a discovery lane switched on for paper trading


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def cfg_with(**sections) -> dict:
    """The shipped config with some keys changed (laid over it section by section)."""
    return config.merge(CFG, sections)


def bank(store=None, live=False, clock=None, **sections) -> Bankroll:
    return Bankroll(cfg_with(**sections), store, live=live, **({"clock": clock} if clock else {}))


def ask(b: Bankroll, want: float, *, lane="celebrity", mint="MintAAA", cash=1000.0, banked=None, held=None, **kw) -> Allow:
    return b.allow(lane=lane, mint=mint, want_usd=want, cash=cash, banked=cash if banked is None else banked,
                   open_positions=held or {}, **kw)


def holding(n: int, lane: str = "celebrity", cost: float = 50.0) -> dict:
    return {f"Held{i}": (cost, lane) for i in range(n)}


def lock(b: Bankroll, usd: float) -> None:
    """Put `usd` into the vault the way the bot does: a new profit high of twice that."""
    b.vault.ensure(0.0)
    assert b.vault.sweep(2 * usd, 10 * usd) == pytest.approx(usd)


def vault_row(store: Store) -> str | None:
    r = store.db.execute("SELECT value FROM kv WHERE key='vault'").fetchone()
    return r[0] if r else None


def ledger_rows(store: Store) -> list[tuple]:
    return [tuple(r) for r in store.db.execute("SELECT kind, usd, locked_after, hwm_after FROM vault_ledger ORDER BY rowid")]


# ── the cap ──────────────────────────────────────────────────
def test_cap_after_multiplier():
    b = bank()
    te = b.te(1000, 1000)
    want = te * b.risk_pct("celebrity") / 100 * 2.0                  # 10% risk x 2.0 smart-money multiplier
    assert (te, want) == (1000, 200)
    a = ask(b, want)
    assert a.ok and a.reason == "" and a.size == pytest.approx(150) and a.ceiling == pytest.approx(150)
    a = ask(b, 100)                                                  # a wish under the cap passes untouched
    assert a.ok and a.size == pytest.approx(100) and a.ceiling == pytest.approx(150)
    for mult in (1.5, 3, 10, 1000):                                  # whatever the multipliers come to
        assert ask(b, 100 * mult).size == pytest.approx(150)
    assert ask(b, 200, cash=400).size == pytest.approx(60)           # the cap follows the bankroll ...
    assert ask(bank(bankroll={"max_position_pct": 5}), 200).size == pytest.approx(50)     # ... and the config number
    # an order too small to place is refused, not rounded up
    small = ask(b, 4.99)
    assert not small.ok and small.reason == "size.no_cash" and small.size == 0 and small.ceiling == pytest.approx(150)
    assert ask(b, 5).ok
    # a wish that is not a number buys nothing
    for junk in (float("nan"), float("inf"), -50, None, "lots"):
        assert not ask(b, junk).ok
    # every refusal code has plain words for the log, and the two old log texts are unchanged
    assert REASONS["size.slots"] == "all position slots full"
    assert REASONS["size.no_cash"] == "no free cash outside the reserve"


def test_cap_counts_cost_already_held():
    b = bank()
    held = {"MintAAA": (100.0, "celebrity")}
    a = ask(b, 200, held=held)                                       # $100 already in this coin: only $50 of room left
    assert a.ok and a.size == pytest.approx(50) and a.ceiling == pytest.approx(50)
    assert ask(b, 200, mint="MintBBB", held=held).size == pytest.approx(150)     # another coin has its own cap
    for cost in (150.0, 400.0):                                      # at or over the cap: nothing more, never negative
        full = ask(b, 200, held={"MintAAA": (cost, "celebrity")})
        assert not full.ok and full.reason == "size.no_cash" and full.ceiling == 0 and full.size == 0


def test_absolute_cap_dial():
    a = ask(bank(bankroll={"max_position_usd": 80}), 200)
    assert a.ok and a.size == pytest.approx(80) and a.ceiling == pytest.approx(80)
    assert ask(bank(bankroll={"max_position_usd": 0}), 200).size == pytest.approx(150)      # 0 = off
    assert ask(bank(bankroll={"max_position_usd": 500}), 200).size == pytest.approx(150)    # the tighter of the two
    b = bank(bankroll={"max_position_usd": 80})
    assert ask(b, 200, held={"MintAAA": (30.0, "celebrity")}).ceiling == pytest.approx(50)  # held cost counts here too
    assert ask(b, 200, caution=True).ceiling == pytest.approx(35)
    assert b.quote_size("celebrity", 2000, 2000) == pytest.approx(80)


def test_caution_ceiling():
    b = bank()
    a = ask(b, 200, caution=True)                                    # 3.5% of a $1,000 tradable bankroll
    assert a.ok and a.size == pytest.approx(35) and a.ceiling == pytest.approx(35)
    assert ask(b, 200).ceiling == pytest.approx(150)                 # only with caution
    assert ask(b, 20, caution=True).size == pytest.approx(20)        # a limit, not a target
    assert ask(b, 200, cash=500, caution=True).ceiling == pytest.approx(17.5)
    assert ask(bank(hackguard={"caution_max_pct": 1}), 200, caution=True).ceiling == pytest.approx(10)
    # caution can only lower a ceiling: $130 already in the coin leaves $20, and caution does not lift that
    assert ask(b, 200, caution=True, held={"MintAAA": (130.0, "celebrity")}).ceiling == pytest.approx(20)
    # start-up check: at the shipped $500 a caution order ($17.50) still carries its fees (they need $16) ...
    assert bank().viability() == []
    # ... at $400 it cannot ($14), and the owner is told in plain words
    warnings = bank(bankroll={"starting_usd": 400}).viability()
    assert len(warnings) == 1 and "First coin posts cannot be bought at this bankroll" in warnings[0]
    assert "$14.00" in warnings[0] and "$16.00" in warnings[0]
    assert len(bank(hackguard={"caution_max_pct": 1}).viability()) == 1
    assert len(bank(bankroll={"max_position_usd": 10}).viability()) == 1       # the dial caps caution orders too
    assert bank(bankroll={"starting_usd": 400}, execution={"network_fee_usd": 0}).viability() == []


def test_reserve_and_cap_exclude_vault():
    b = bank()
    lock(b, 400)
    assert b.te(1000, 1000) == pytest.approx(600)                    # $400 of the $1,000 is locked
    a = ask(b, 200)                                                  # cap = 15% of 600, not of 1,000
    assert a.ok and a.size == pytest.approx(90) and a.ceiling == pytest.approx(90)
    assert ask(b, 200, caution=True).ceiling == pytest.approx(21)    # 3.5% of 600
    assert b.quote_size("celebrity", 1000, 1000) == pytest.approx(60)
    # reserve: 30% of TE stays put, and only cash outside the vault can be spent
    other = {"MintBBB": (360.0, "celebrity")}
    a = ask(b, 200, cash=640, banked=1000, held=other)               # free cash 240, reserve 180 -> 60
    assert a.ok and a.size == pytest.approx(60) and a.ceiling == pytest.approx(60)
    a = ask(b, 200, cash=500, banked=1000, held=other)               # free cash 100 is inside the reserve
    assert not a.ok and a.reason == "size.no_cash" and a.ceiling == 0
    # with nothing locked the same wallet could spend up to the plain cap
    assert ask(bank(), 200, cash=640, banked=1000, held=other).size == pytest.approx(150)


# ── slots and discovery lanes ────────────────────────────────
def test_discovery_slot_rules():
    clock = Clock()
    b = bank(clock=clock, lanes={"cluster": PAPER_LIVE, "trend": PAPER_LIVE})
    assert b.mode("cluster") == "live" and b.risk_pct("cluster") == 2
    a = ask(b, 1000, lane="cluster")                                 # discovery size: 4% of TE at most
    assert a.ok and a.size == pytest.approx(40) and a.would_fit
    # a second discovery position is refused, whichever discovery lane holds the first
    a = ask(b, 20, lane="cluster", held={"MintBBB": (20.0, "trend")})
    assert not a.ok and a.reason == "budget.discovery" and a.size == 0 and not a.would_fit
    assert ask(b, 20, lane="trend", held={"MintBBB": (20.0, "cluster")}).reason == "budget.discovery"
    assert ask(b, 20, lane="cluster", held={"MintBBB": (20.0, "caller")}).ok     # an old lane's position is not one
    assert ask(b, 20, lane="cluster", held={"MintBBB": (20.0, "")}).ok           # nor one bought before lanes existed
    # the last free slot is kept for a celebrity post
    assert ask(b, 20, lane="cluster", held=holding(3)).reason == "budget.reserved"
    assert ask(b, 20, lane="cluster", held=holding(2)).ok
    # buys per day, per lane
    b.note_buy("cluster")
    assert ask(b, 20, lane="cluster").ok
    b.note_buy("cluster")
    a = ask(b, 20, lane="cluster")
    assert not a.ok and a.reason == "budget.day" and not a.would_fit
    assert ask(b, 20, lane="trend").ok                               # the other lane has its own count
    clock.t += DAY                                                   # a new UTC day
    assert ask(b, 20, lane="cluster").ok
    # the celebrity lane is touched by none of the three
    for _ in range(9):
        b.note_buy("celebrity")
    assert ask(b, 100, held={"MintBBB": (20.0, "trend")}).ok
    assert ask(b, 100, held=holding(3)).size == pytest.approx(100)
    assert ask(b, 100, held={**holding(2), "MintBBB": (20.0, "cluster")}).ok
    # all slots taken stops every lane
    for lane in ("celebrity", "cluster"):
        full = ask(b, 100, lane=lane, held=holding(4))
        assert not full.ok and full.reason == "size.slots" and not full.would_fit
    assert ask(bank(bankroll={"max_open_positions": 5}), 100, held=holding(4)).ok
    # the three numbers come from the config
    loose = bank(lanes={"cluster": PAPER_LIVE, "discovery_slots": 2, "reserved_for_celebrity": 0})
    assert ask(loose, 20, lane="cluster", held={"MintBBB": (20.0, "trend")}).ok
    assert ask(loose, 20, lane="cluster", held=holding(3)).ok
    once = bank(lanes={"cluster": dict(PAPER_LIVE, max_buys_per_day=1)})
    once.note_buy("cluster")
    assert ask(once, 20, lane="cluster").reason == "budget.day"
    # a discovery lane cannot be given a cap above the general one
    assert ask(bank(lanes={"cluster": dict(PAPER_LIVE, max_position_pct=60)}), 1000, lane="cluster").ceiling == pytest.approx(150)


def test_shadow_allow_consumes_nothing(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    b = bank(store, lanes={"cluster": PAPER_LIVE})
    lock(b, 100)
    before = (vault_row(store), ledger_rows(store))
    full = holding(4)
    # every slot taken: a real order is refused, a shadow look is not - same size, and it says it would not fit
    assert ask(b, 200, cash=1100, held=full).reason == "size.slots"
    a = ask(b, 200, cash=1100, held=full, shadow=True)
    assert a.ok and a.reason == "" and not a.would_fit
    assert a.size == pytest.approx(150) == pytest.approx(ask(b, 200, cash=1100).size) and a.ceiling == pytest.approx(150)
    assert ask(b, 200, cash=1100, shadow=True).would_fit             # with room it says so
    # the discovery rules do not refuse a shadow look either
    b.note_buy("cluster"), b.note_buy("cluster")
    for held in ({"MintBBB": (20.0, "trend")}, holding(3), {}):      # budget.discovery, budget.reserved, budget.day
        real, look = ask(b, 20, lane="cluster", cash=1100, held=held), ask(b, 20, lane="cluster", cash=1100, held=held, shadow=True)
        assert not real.ok and real.reason.startswith("budget.")
        assert look.ok and look.size == pytest.approx(20) and not look.would_fit
    # the shipped shadow lanes are sized the same way: discovery cap, nothing bought
    plain = bank()
    assert plain.mode("trend") == "shadow"
    assert ask(plain, 500, lane="trend", shadow=True).size == pytest.approx(40)
    # the money rules still refuse: too small, or locked money missing from the wallet
    assert ask(b, 2, cash=1100, held=full, shadow=True).reason == "size.no_cash"
    assert ask(b, 200, cash=50, banked=900, shadow=True).reason == "size.vault_short"
    # nothing was consumed: no slot, no counter, no vault change
    assert full == holding(4)
    for _ in range(10):
        ask(b, 20, lane="trend", shadow=True)
    assert ask(b, 20, lane="trend", cash=1100).would_fit             # ten looks did not use up the lane's day
    assert (vault_row(store), ledger_rows(store)) == before


def test_quote_size_largest_base_risk_and_floor():
    b = bank()
    assert b.quote_size("celebrity", 2000, 2000) == pytest.approx(200)       # 10% of TE, inside the 15% cap
    assert b.quote_size("trend", 2000, 2000) == pytest.approx(50)            # 2% = $40, never under round_trip_usd
    assert b.quote_size("cluster", 2000, 2000) == pytest.approx(50)
    assert b.quote_size("celebrity", 500, 500) == pytest.approx(50)          # at the shipped bankroll: as before
    assert b.quote_size("trend", 10_000, 10_000) == pytest.approx(200)       # a discovery lane's own 2%
    for lane in OLD_LANES:
        assert b.quote_size(lane, 2000, 2000) == pytest.approx(200)
    # the largest base risk of any profile is quoted, because the profile is not known yet
    assert CFG["profiles"]["early"]["risk_per_trade_pct"] == 4
    assert bank(profiles={"early": {"risk_per_trade_pct": 12}}).quote_size("celebrity", 2000, 2000) == pytest.approx(240)
    assert bank(profiles={"early": {"risk_per_trade_pct": 12}}).quote_size("trend", 10_000, 10_000) == pytest.approx(200)
    # ... but never more than one coin may hold
    assert bank(bankroll={"risk_per_trade_pct": 20}).quote_size("celebrity", 2000, 2000) == pytest.approx(300)
    assert bank(bankroll={"max_position_usd": 120}).quote_size("celebrity", 2000, 2000) == pytest.approx(120)
    assert bank(checks={"round_trip_usd": 75}).quote_size("celebrity", 500, 500) == pytest.approx(75)
    # measured on the tradable bankroll
    lock(b, 500)
    assert b.quote_size("celebrity", 2000, 2000) == pytest.approx(150)
    # risk per trade: a discovery lane keeps its own number, the old lanes follow the profile
    assert b.risk_pct("trend") == 2 and b.risk_pct("trend", 10) == 2 and b.risk_pct("never-heard-of") == 2
    assert b.risk_pct("celebrity") == 10 and b.risk_pct("celebrity", 4) == 4 and b.risk_pct("caller", None) == 10
    assert bank(lanes={"trend": {"risk_per_trade_pct": 1}}).risk_pct("trend") == 1


# ── the vault ────────────────────────────────────────────────
def test_vault_worked_example_with_deposit(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    b = bank(store)
    v = b.vault
    assert v.persistent and b.persistent

    def free(cash):
        return cash - v.state()["locked"]

    cash = 500.0                                                     # start: no profit, everything tradable
    v.ensure(0.0)
    assert b.te(cash, cash) == pytest.approx(500)
    cash = 700.0                                                     # a winner closes: banked profit +200
    assert v.sweep(200, free(cash)) == pytest.approx(100)            # half of the step is locked
    assert v.state() == {"locked": 100.0, "hwm": 200.0, "pending": [], "sweeps": 1}
    te = b.te(cash, cash)
    assert te == pytest.approx(600)
    a = ask(b, te * b.risk_pct("celebrity") / 100, cash=cash)        # the next 10% entry
    assert a.ok and a.size == pytest.approx(60)
    cash = 650.0                                                     # profit falls back to +150: no change
    assert v.sweep(150, free(cash)) == 0.0
    assert v.state() == {"locked": 100.0, "hwm": 200.0, "pending": [], "sweeps": 1}
    cash = 760.0                                                     # +260: a new high, step 60
    assert v.sweep(260, free(cash)) == pytest.approx(30)
    assert v.state() == {"locked": 130.0, "hwm": 260.0, "pending": [], "sweeps": 2}
    assert b.te(cash, cash) == pytest.approx(630)
    cash += 1000                                                     # the owner adds $1,000: profit is unchanged
    assert v.sweep(260, free(cash)) == 0.0
    assert v.state()["locked"] == pytest.approx(130) and b.te(cash, cash) == pytest.approx(1630)
    # the ledger tells the same story, and the row is what the design says
    assert ledger_rows(store) == [("sweep", 100.0, 100.0, 200.0), ("sweep", 30.0, 130.0, 260.0)]
    assert json.loads(vault_row(store)) == {"locked": 130.0, "hwm": 260.0, "pending": [], "sweeps": 2}
    assert [e["kind"] for e in v.ledger()] == ["sweep", "sweep"] and v.ledger(1)[0]["usd"] == pytest.approx(30)


def test_vault_ignores_unrealised_recovery_and_cash_moves():
    def banked_profit(closed: float, positions: list[dict]) -> float:
        """Banked profit as the engine counts it: open positions at the lower of cost or market."""
        return closed + sum(p["realized"] - p["fees"] - p["cost"] + p["qty"] * min(p["price"], p["entry"]) for p in positions)

    v = Vault(None, CFG)
    v.ensure(0.0)
    assert v.sweep(200, 700) == pytest.approx(100)
    held = (100.0, 200.0, [], 1)                                     # locked, high-water mark, pending, sweeps
    same = lambda: tuple(v.state().values()) == held                 # noqa: E731
    # an open position five times up is not banked profit: nothing is locked on paper gains
    runner = {"realized": 0.0, "fees": 0.0, "cost": 100.0, "qty": 100.0, "entry": 1.0, "price": 5.0}
    assert banked_profit(200, [runner]) == 200 and v.sweep(banked_profit(200, [runner]), 600) == 0.0 and same()
    # ... while a position under water does lower it
    assert banked_profit(200, [dict(runner, price=0.4)]) == pytest.approx(140)
    # a fall and a climb back to the old level
    for pnl in (120, -300, 150, 199.99, 200):
        assert v.sweep(pnl, 600) == 0.0 and same()
    # a deposit and a withdrawal change the cash, not the profit
    for free_cash in (5600, 50_000, 300, 0):
        assert v.sweep(200, free_cash) == 0.0 and same()
    # a small step waits (half of it is under $10) and is not forgotten
    assert v.sweep(219.99, 600) == 0.0 and same()
    assert v.sweep(230, 600) == pytest.approx(15)                    # counted from 200, not from 219.99
    assert v.state()["hwm"] == 230
    assert v.sweep(250, 600) == pytest.approx(10)                    # exactly the smallest step
    assert bankroll.Vault(None, cfg_with(vault={"min_sweep_usd": 40})).sweep(60, 500) == 0.0
    # never more than the free cash is locked; the mark still moves, so the step is not locked twice
    short = Vault(None, CFG)
    short.ensure(0.0)
    assert short.sweep(1000, 120) == pytest.approx(120)
    assert short.state()["locked"] == pytest.approx(120) and short.state()["hwm"] == 1000
    assert short.sweep(1000, 50_000) == 0.0
    tight = Vault(None, CFG)
    tight.ensure(0.0)
    assert tight.sweep(400, -75) == 0.0 and tight.state()["locked"] == 0 and tight.state()["hwm"] == 400
    # the share is the config's
    quarter = Vault(None, cfg_with(vault={"sweep_pct": 25}))
    quarter.ensure(0.0)
    assert quarter.sweep(200, 700) == pytest.approx(50)
    # profit made before the vault existed is not locked afterwards
    late = Vault(None, CFG)
    late.ensure(300.0)
    assert late.state() == {"locked": 0.0, "hwm": 300.0, "pending": [], "sweeps": 0}
    assert late.sweep(300, 900) == 0.0 and late.sweep(340, 900) == pytest.approx(20)
    first_use = Vault(None, CFG)
    assert first_use.sweep(500, 900) == 0.0 and first_use.state()["hwm"] == 500      # created by the sweep itself
    loser = Vault(None, CFG)
    loser.ensure(-80.0)
    assert loser.state()["hwm"] == 0 and loser.sweep(-20, 400) == 0.0                # losses never raise the mark
    for junk in (float("nan"), float("inf"), None):
        assert v.sweep(junk, 600) == 0.0 and v.sweep(9999, junk) == 0.0


def test_vault_idempotent_across_objects(tmp_path):
    path = tmp_path / "t.sqlite"
    bot, cli = Vault(Store(path), CFG), Vault(Store(path), CFG)      # two connections: a running bot and the command line
    bot.ensure(0.0)
    assert bot.sweep(200, 700) == pytest.approx(100)
    assert cli.sweep(200, 600) == 0.0                                # the same profit is not locked twice
    assert Vault(Store(path), CFG).sweep(200, 600) == 0.0            # nor after a restart
    assert cli.state() == bot.state() == {"locked": 100.0, "hwm": 200.0, "pending": [], "sweeps": 1}
    # nothing is remembered between calls: each side sees what the other wrote
    assert cli.moved(40) == pytest.approx(40)
    assert bot.state()["locked"] == pytest.approx(60)
    assert bot.sweep(300, 700) == pytest.approx(50)
    assert cli.state()["locked"] == pytest.approx(110) and cli.state()["hwm"] == 300
    assert cli.state()["sweeps"] == 2 and len(cli.ledger()) == 3
    # a row that already exists is never re-created
    cli.ensure(5000.0)
    assert bot.state()["hwm"] == 300


def test_vault_release_delay_and_cancel(tmp_path):
    clock = Clock()
    store = Store(tmp_path / "t.sqlite")
    b = bank(store, clock=clock)
    v = b.vault
    lock(b, 130)
    t0 = clock.t
    at = v.release(50)
    assert at == pytest.approx(t0 + 72 * HOUR)                       # the config's 72 hours
    assert v.state()["locked"] == pytest.approx(130) and v.state()["pending"] == [{"usd": 50.0, "at": at}]
    clock.t = at - 1                                                 # not yet
    assert v.state()["locked"] == pytest.approx(130) and b.te(1000, 1000) == pytest.approx(870)
    clock.t = at                                                     # due: applied by the next read, no scheduler
    assert b.te(1000, 1000) == pytest.approx(920)
    assert v.state() == {"locked": 80.0, "hwm": 260.0, "pending": [], "sweeps": 1}
    assert [r[0] for r in ledger_rows(store)] == ["sweep", "release_request", "release"]
    assert ledger_rows(store)[-1] == ("release", 50.0, 80.0, 260.0)
    # asking for more than is locked queues only what is there; nothing is left to ask for twice
    at2 = v.release(500)
    assert v.state()["pending"] == [{"usd": 80.0, "at": at2}]
    with pytest.raises(ValueError):
        v.release(10)
    # cancel clears the queue: the delay passes and the money is still locked
    assert v.cancel() == 1 and v.state()["pending"] == [] and v.cancel() == 0
    clock.t = at2 + DAY
    assert v.state()["locked"] == pytest.approx(80) and b.te(1000, 1000) == pytest.approx(920)
    assert [r[0] for r in ledger_rows(store)][-2:] == ["release_request", "cancel"]
    # two requests wait side by side and each comes due on its own
    first = v.release(30)
    clock.t += HOUR
    second = v.release(20)
    assert second == pytest.approx(first + HOUR) and len(v.state()["pending"]) == 2
    clock.t = first
    assert v.state()["locked"] == pytest.approx(50) and len(v.state()["pending"]) == 1
    # money moved out meanwhile cannot be released a second time
    assert v.moved(45) == pytest.approx(45)
    clock.t = second
    assert v.state()["locked"] == 0 and v.state()["pending"] == []
    # nothing locked, or not an amount: refused
    for bad in (10, 0, -5, float("nan"), None):
        with pytest.raises(ValueError):
            v.release(bad)
    with pytest.raises(ValueError):
        Vault(None, CFG).release(10)
    # the delay is the config's number
    quick = Vault(None, cfg_with(vault={"release_delay_hours": 1}), clock)
    quick.ensure(0.0)
    quick.sweep(100, 500)
    assert quick.release(10) == pytest.approx(clock.t + HOUR)


def test_vault_moved_keeps_te():
    b = bank()
    v = b.vault
    lock(b, 100)
    cash = 700.0
    assert b.te(cash, cash) == pytest.approx(600)
    assert v.moved(40) == pytest.approx(40)                          # the owner moved $40 of it out of the wallet
    cash -= 40
    assert v.state()["locked"] == pytest.approx(60) and b.te(cash, cash) == pytest.approx(600)
    assert v.moved(60) == pytest.approx(60)                          # and the rest
    cash -= 60
    assert v.state()["locked"] == 0 and b.te(cash, cash) == pytest.approx(600)
    assert ask(b, 60, cash=cash).size == pytest.approx(60)
    assert v.state()["hwm"] == 200                                   # the profit mark is not touched
    assert [e["kind"] for e in v.ledger()] == ["sweep", "moved", "moved"]
    # more than was locked: only the locked part counts, and the caller is told how much that was
    lock2 = bank()
    lock(lock2, 30)
    assert lock2.vault.moved(999) == pytest.approx(30) and lock2.vault.state()["locked"] == 0
    assert lock2.vault.moved(10) == 0.0                              # nothing locked: nothing happens
    assert Vault(None, CFG).moved(10) == 0.0
    for bad in (0, -1, float("inf"), "ten"):
        with pytest.raises(ValueError):
            v.moved(bad)


def test_vault_short_and_unreadable_refuse(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    b = bank(store)
    lock(b, 600)
    assert ask(b, 50, cash=700).ok
    # locked money left the wallet and nobody said so: buys stop, whatever the positions are worth
    a = ask(b, 50, cash=100, banked=2000)
    assert not a.ok and a.reason == "size.vault_short" and a.size == 0
    assert ask(b, 50, cash=599.98, banked=2000).reason == "size.vault_short"
    assert ask(b, 50, cash=599.995, banked=2000).reason != "size.vault_short"        # a cent of rounding is not "short"
    assert any("cash is below the locked amount" in line for line in b.status_lines(100, 2000))
    assert b.vault.moved(600) == pytest.approx(600)                  # the owner says so: buys resume
    assert ask(b, 10, cash=100).size == pytest.approx(10)

    # a vault record that cannot be trusted: no buy, nothing tradable, and the record is left as it is
    lock2 = lambda: store.db.execute("SELECT value FROM kv WHERE key='vault'").fetchone()[0]     # noqa: E731
    good = lock2()
    damaged = ["{not json", "[]", '"text"', "null", "7", '{"hwm": 0}', '{"locked": "abc", "hwm": 0}',
               '{"locked": -5, "hwm": 0}', '{"locked": NaN, "hwm": 0}', '{"locked": 5, "hwm": Infinity}',
               '{"locked": 5, "hwm": 0, "pending": [{"usd": 5}]}', '{"locked": 5, "hwm": 0, "pending": 3}',
               '{"locked": 5, "hwm": 0, "pending": [{"usd": -5, "at": 1}]}', '{"locked": null, "hwm": 0}']
    for bad in damaged:
        store.db.execute("UPDATE kv SET value=? WHERE key='vault'", (bad,))
        a = ask(b, 50, cash=700)
        assert not a.ok and a.reason == "size.vault_unreadable" and a.size == 0 and a.ceiling == 0, bad
        assert ask(b, 50, cash=700, shadow=True).reason == "size.vault_unreadable", bad
        assert b.te(700, 700) == 0.0, bad
        assert b.quote_size("celebrity", 700, 700) == CFG["checks"]["round_trip_usd"], bad
        with pytest.raises(VaultError):
            b.vault.state()
        for change in (lambda: b.vault.moved(5), lambda: b.vault.release(5), b.vault.cancel, lambda: b.vault.ensure(0)):
            with pytest.raises(VaultError):
                change()
        assert b.vault.sweep(5000, 700) == 0.0                       # a sell must never fail because of the vault
        assert "unreadable" in b.status_lines(700, 700)[0]
        assert lock2() == bad and ledger_rows(store)[-1][0] == "moved"                # never overwritten
    store.db.execute("UPDATE kv SET value=? WHERE key='vault'", (good,))
    assert ask(b, 50, cash=700).ok
    # the database itself gone: same answer
    store.db.close()
    assert ask(b, 50, cash=700).reason == "size.vault_unreadable" and b.vault.sweep(5000, 700) == 0.0
    # and in memory
    mem = bank()
    mem.vault._mem = "junk"
    assert ask(mem, 50).reason == "size.vault_unreadable"


def test_vault_disabled(tmp_path):
    store = Store(tmp_path / "t.sqlite")
    off = bank(store, vault={"enabled": False})
    off.vault.ensure(0.0)
    assert off.vault.sweep(200, 700) == 0.0 and off.vault.sweep(5000, 9000) == 0.0
    assert off.vault.state() == {"locked": 0.0, "hwm": 0.0, "pending": [], "sweeps": 0}
    assert off.te(700, 700) == pytest.approx(700)
    assert ask(off, 200, cash=700).size == pytest.approx(105)        # 15% of everything
    assert vault_row(store) is None and ledger_rows(store) == []     # nothing was written at all
    assert any("switched off" in line for line in off.status_lines(700, 700))
    # switched on, the same calls lock
    on = bank(store)
    on.vault.ensure(0.0)
    assert on.vault.sweep(200, 700) == pytest.approx(100)
    # switching it off later locks nothing new, but what is already locked stays locked until it is released
    off = bank(store, vault={"enabled": False})
    assert off.vault.sweep(5000, 9000) == 0.0
    assert off.vault.state()["locked"] == pytest.approx(100) and off.vault.state()["hwm"] == 5000   # high followed
    assert off.te(700, 700) == pytest.approx(600)
    on = bank(store)                                     # on again: profit made while it was off stays unlocked
    assert on.vault.sweep(5010, 9000) == 0.0 and on.vault.state()["locked"] == pytest.approx(100)


def test_vault_in_memory_without_store(tmp_path):
    clock = Clock()
    b = Bankroll(CFG, clock=clock)
    v = b.vault
    assert b.persistent is False and v.persistent is False and b.live is False
    assert Bankroll(CFG, Store(tmp_path / "t.sqlite")).persistent is True
    # the same story as with a store, including the first use from an order
    assert ask(b, 50, cash=500).size == pytest.approx(50)            # the row is created here, at profit 0
    assert v.sweep(200, 700) == pytest.approx(100) and b.te(700, 700) == pytest.approx(600)
    assert v.sweep(150, 550) == 0.0 and v.sweep(260, 660) == pytest.approx(30)
    assert b.te(1760, 1760) == pytest.approx(1630)
    at = v.release(30)
    assert v.cancel() == 1
    at = v.release(30)
    clock.t = at
    assert v.state()["locked"] == pytest.approx(100)
    assert v.moved(100) == pytest.approx(100) and b.te(1660, 1660) == pytest.approx(1660)
    assert [e["kind"] for e in v.ledger()] == ["sweep", "sweep", "release_request", "cancel", "release_request",
                                               "release", "moved"]
    assert ask(b, 50, cash=20, banked=20).reason == "size.no_cash"
    # two in-memory vaults share nothing, and handing out the state hands out a copy
    other = Vault(None, CFG)
    assert other.state()["hwm"] == 0 and other.ledger() == []
    v.state()["locked"] = 999
    v.state()["pending"].append({"usd": 1, "at": 0})
    assert v.state()["locked"] == 0 and v.state()["pending"] == []
    # the vault section alone is accepted as well as the whole config
    assert Vault(None, {"sweep_pct": 20}).cfg == dict(config.DEFAULTS["vault"], sweep_pct=20)
    assert Vault(None, {}).cfg == config.DEFAULTS["vault"] == Vault(None, CFG).cfg


# ── lanes and modes ──────────────────────────────────────────
def test_lane_of_maps_signals_and_fails_closed():
    assert lane_of("@somebody") == "celebrity" and lane_of("@somebody", "celebrity") == "celebrity"
    assert lane_of("@somebody", "caller") == "caller"
    assert lane_of("narrative:@somebody") == "narrative" and lane_of("wallet:Some Trader") == "wallet"
    assert lane_of("dip:@somebody") == "dip" and lane_of("kol-cluster") == "cluster" and lane_of("trend") == "trend"
    # the tier only matters for an account's own post
    assert lane_of("wallet:Some Trader", "caller") == "wallet" and lane_of("trend", "caller") == "trend"
    # anything the bot cannot place is `other`, which only records
    for unknown in ("", "@", "test", "Trend", "trend:x", "cluster", "kol", "narrative", "dip", "wallet", None, 7):
        assert lane_of(unknown) == "other", unknown
    assert lane_of("@somebody", "watchdog") == "other" and lane_of("@somebody", "") == "other"
    assert bank().mode("other") == "shadow"


def test_discovery_lane_never_live_with_real_money():
    real, paper = bank(live=True), bank()
    assert real.live is True
    for lane in OLD_LANES:
        assert real.mode(lane) == "live" == paper.mode(lane)         # the old lanes trade as before
    for lane in ("cluster", "trend", "other", "", "never-heard-of", "budget", "promotion", "discovery_slots"):
        assert real.mode(lane) == "shadow" == paper.mode(lane)       # shipped: discovery only records
        assert real.lane_cfg(lane)["discovery"] is True
    assert real.lane_cfg("never-heard-of") == DISCOVERY_DEFAULT      # an unknown lane gets every default
    assert real.lane_cfg("cluster") == {**DISCOVERY_DEFAULT, "force_live": False}
    assert real.lane_cfg("other") == DISCOVERY_DEFAULT               # missing keys are filled in
    assert real.lane_cfg("trend")["poll_seconds"] == 300 and real.lane_cfg("celebrity") == {"mode": "live", "discovery": False}
    # whatever the file says, a discovery lane is never live with real money
    modes = ("live", "shadow", "off", "LIVE", "", None, True, 1)
    for lane in ("cluster", "trend", "other", "never-heard-of"):
        for mode in modes:
            for force in (True, False, "true", 1, None):
                for discovery in (True, False, None, 0, "no"):
                    section = {"mode": mode, "force_live": force, "discovery": discovery}
                    got = bank(live=True, lanes={lane: section}).mode(lane)
                    assert got == ("off" if mode == "off" else "shadow"), (lane, section)
                    assert got != "live"
    # an old lane the owner marks as discovery follows the discovery rule too
    marked = {"caller": {"mode": "live", "discovery": True, "force_live": True}}
    assert bank(live=True, lanes=marked).mode("caller") == "shadow" and bank(lanes=marked).mode("caller") == "live"
    assert bank(lanes=marked).risk_pct("caller", 10) == 2


def test_force_live_is_paper_only(tmp_path):
    for lane in ("cluster", "trend"):
        assert bank(lanes={lane: PAPER_LIVE}).mode(lane) == "live"                   # paper: trades, on purpose
        assert bank(live=True, lanes={lane: PAPER_LIVE}).mode(lane) == "shadow"      # real money: never
        assert bank(lanes={lane: {"mode": "live"}}).mode(lane) == "shadow"           # `live` alone is not enough
        assert bank(lanes={lane: {"mode": "live", "force_live": "true"}}).mode(lane) == "shadow"     # must be a real yes
        assert bank(lanes={lane: {"mode": "shadow", "force_live": True}}).mode(lane) == "shadow"
        assert bank(lanes={lane: {"mode": "off", "force_live": True}}).mode(lane) == "off"
    assert bank(lanes={"new-lane": PAPER_LIVE}).mode("new-lane") == "live"
    # `discovery: false` in the file does not turn a discovery lane into an ordinary one
    full = bank(lanes={"trend": {"mode": "live", "discovery": False}})
    assert full.mode("trend") == "shadow" and full.risk_pct("trend", 10) == 2
    # the old one-line switch: read as the cluster lane on paper, at discovery size - and shadow with real money
    (tmp_path / "celebrities.yaml").write_text("[]", encoding="utf-8")
    old = (FIXTURES / "config_before.yaml").read_text(encoding="utf-8")
    flag = "allow_cluster_entries_without_celebrity"
    assert f"{flag}: false" in old
    (tmp_path / "config.yaml").write_text(old.replace(f"{flag}: false", f"{flag}: true"), encoding="utf-8")
    legacy = config.load(tmp_path / "config.yaml")
    paper, real = Bankroll(legacy), Bankroll(legacy, live=True)
    assert paper.mode("cluster") == "live" and real.mode("cluster") == "shadow"
    assert paper.risk_pct("cluster", 10) == 2
    assert ask(paper, 1000, lane="cluster").size == pytest.approx(40)                # 4% of TE, not 15%
    (tmp_path / "config.yaml").write_text(old, encoding="utf-8")                     # the flag as shipped: only records
    assert Bankroll(config.load(tmp_path / "config.yaml")).mode("cluster") == "shadow"


def test_existing_lane_can_be_set_to_shadow():
    for lane in OLD_LANES:
        for live in (False, True):
            assert bank(live=live).mode(lane) == "live"
            assert bank(live=live, lanes={lane: {"mode": "shadow"}}).mode(lane) == "shadow"
            assert bank(live=live, lanes={lane: {"mode": "off"}}).mode(lane) == "off"
            for junk in ("Live", "on", "", None, True):              # not one of the three words: record only
                assert bank(live=live, lanes={lane: {"mode": junk}}).mode(lane) == "shadow"
        only = bank(lanes={lane: {"mode": "shadow"}})                # one lane's switch touches no other lane
        assert [only.mode(x) for x in OLD_LANES if x != lane] == ["live"] * 4
        # an old lane needs no force_live and keeps the ordinary size
        assert bank(lanes={lane: {"mode": "live", "force_live": False}}).mode(lane) == "live"
        assert only.risk_pct(lane) == 10 and ask(only, 200, lane=lane).size == pytest.approx(150)
    # a config that never heard of lanes behaves like the shipped one
    bare = Bankroll({k: v for k, v in CFG.items() if k not in ("lanes", "vault")})
    assert [bare.mode(x) for x in OLD_LANES] == ["live"] * 5 and bare.mode("cluster") == "shadow"


# ── words for the owner ──────────────────────────────────────
def test_status_lines_for_the_phone():
    clock = Clock()
    b = bank(clock=clock)
    assert b.status_lines(500, 500) == ["Vault: locked $0.00 · tradable $500.00 · cap per coin $75.00"]
    lock(b, 130)
    at = b.vault.release(30)
    lines = b.status_lines(760, 760)
    assert lines[0] == "Vault: locked $130.00 · tradable $630.00 · cap per coin $94.50"
    assert len(lines) == 2 and lines[1].startswith("Vault: $30.00 unlocks ") and lines[1].endswith(" UTC")
    clock.t = at
    assert b.status_lines(760, 760) == ["Vault: locked $100.00 · tradable $660.00 · cap per coin $99.00"]
    assert bank(bankroll={"max_position_usd": 20}).status_lines(500, 500)[0].endswith("cap per coin $20.00")
    short = bank(live=True)
    lock(short, 100)
    assert "vault moved USD --live" in short.status_lines(10, 400)[1]


def test_cmd_vault_status_offline_and_builtins_intact(tmp_path, monkeypatch, capsys):
    def no_network(*a, **k):
        raise AssertionError("the vault command must not open a connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.chdir(tmp_path)                                      # a fresh folder: data/ is created here
    monkeypatch.setenv("COLUMNS", "80")
    argv = ["--config", str(ROOT / "config.yaml"), "vault"]

    def vault(*args, code=None) -> str:
        if code is None:
            main(argv + list(args))
        else:
            with pytest.raises(SystemExit) as stop:
                main(argv + list(args))
            assert stop.value.code == code
        return capsys.readouterr().out

    def value(out: str, name: str) -> str:
        line = next(l for l in out.splitlines() if l.strip().startswith(name))
        return line.strip()[len(name):].split()[0]

    out = vault("status")
    assert "paper money" in out and str(Path("data") / "paper.sqlite") in out
    assert value(out, "locked now") == "$0.00" and value(out, "profit high-water mark") == "$0.00"
    assert value(out, "waiting to unlock") == "nothing"
    assert (tmp_path / "data" / "paper.sqlite").exists() and not (tmp_path / "data" / "live.sqlite").exists()
    assert vault() == out                                            # `status` is what a bare `vault` does
    assert max(len(l) for l in out.splitlines()) < 80                # fits a narrow terminal without wrapping

    # the bot locks some profit; the command line sees it and can change it only in the three listed ways
    bot = Vault(Store.for_mode("paper"), CFG)
    bot.sweep(260, 1000)
    out = vault("status")
    assert value(out, "locked now") == "$130.00" and value(out, "profit high-water mark") == "$260.00"
    assert "profit locked" in out
    out = vault("release", "50")
    assert "$50.00" in out and "unlocks on" in out and "72 h" in out
    assert bot.state()["locked"] == pytest.approx(130) and bot.state()["pending"][0]["usd"] == 50
    assert value(vault("status"), "waiting to unlock") == "$50.00"
    assert "cancelled 1" in vault("cancel") and bot.state()["pending"] == []
    assert "Nothing changed" in vault("cancel")
    out = vault("moved", "30")
    assert "$30.00" in out and "Locked now: $100.00" in out and bot.state()["locked"] == pytest.approx(100)
    assert "Only $100.00 was locked" in vault("moved", "400") and bot.state()["locked"] == 0
    assert "nothing changed" in vault("moved", "5")
    # mistakes are answered in plain words and change nothing
    assert "give the amount in dollars" in vault("moved", code=1)
    assert "give the amount in dollars" in vault("release", code=1)
    assert "above zero" in vault("release", "0", code=1)
    assert "nothing is locked" in vault("release", "10", code=1)
    with pytest.raises(SystemExit) as stop:
        main(argv + ["empty-it"])
    assert stop.value.code == 2
    capsys.readouterr()
    # real money has its own file and its own advice
    out = vault("status", "--live")
    assert "real money" in out and value(out, "locked now") == "$0.00" and "vault moved USD --live" in out
    assert (tmp_path / "data" / "live.sqlite").exists() and bot.state()["hwm"] == 260
    # a damaged record is reported, not papered over
    Store.for_mode("paper").db.execute("UPDATE kv SET value='{oops' WHERE key='vault'")
    out = vault("status", code=1)
    assert "damaged" in out and "does not buy while the record is unreadable" in out

    # the commands that were there before still parse
    for cmd in ("check", "run", "report", "simulate"):
        with pytest.raises(SystemExit) as stop:
            main([cmd, "--help"])
        assert stop.value.code == 0 and f"usage: ctmc {cmd}" in capsys.readouterr().out
    with pytest.raises(SystemExit) as stop:
        main(["--help"])
    assert stop.value.code == 0 and "vault" in capsys.readouterr().out
