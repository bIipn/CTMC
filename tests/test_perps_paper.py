"""Tests for the perps paper broker (ctmc/perps/paper.py, docs/PERPS_SPEC.md 6.10).

Prices sit around an entry of 100 with the stop 2 away, so 1 R is a price move of 2 and the plan's
planned loss (one R in USD) is a round 20. Every rule runs for a long and a mirrored short: `at(side, d)`
is the price d units in the trade's favour and `mbar` builds a 1m bar from offsets in the trade's favour,
so one expected number serves both sides.

Most tests use a duck-typed fake store: it records every write as a deep copy, so a later change to a
Position cannot rewrite history, and it answers reads the way PerpsStore does (open positions oldest
first, a close without a remainder deletes the row, trades keyed by id and piece, realized as an exact
sum). The last section runs the broker against the real PerpsStore on a file under pytest's tmp_path and
reads the file back. Nothing here touches the network or the repository's data folder.
"""
from __future__ import annotations

import copy
import logging
import math
import random
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ctmc.perps import risk, stats
from ctmc.perps.config import perps_section_config, variant_config
from ctmc.perps.exits import ExitManager
from ctmc.perps.models import Action, Bar, ClosedTrade, ExitInputs, Plan, Position, Reject, Setup, StoreError
from ctmc.perps.paper import PerpsPaperBroker
from ctmc.perps.store import PerpsStore

PCFG = perps_section_config({})
COSTS = PCFG["costs"]
MMR = PCFG["maintenance_margin"]
TAKER = COSTS["taker_fee"]
MAKER = COSTS["maker_fee"]
SLIP = COSTS["stop_slippage_bps"] / 1e4
OVER = COSTS["overshoot_frac"]
EVENT = COSTS["event_slip_mult"]
T0 = 1767225600          # 2026-01-01 00:00 UTC, a minute boundary
SIDES = ("long", "short")
LA = "America/Los_Angeles"
FILL_KEYS = {"id", "ts", "variant", "symbol", "side", "kind", "px", "qty", "fee", "reason"}
ENTRY_FEE = 1000.0 * TAKER   # taker fee on the 1000 notional of every default plan


# ---------------------------------------------------------------------------------------------- #
# prices and builders

def sgn(side: str) -> int:
    return 1 if side == "long" else -1


def at(side: str, d: float, base: float = 100.0) -> float:
    """The price d units in the trade's favour from base (a negative d is against the trade)."""
    return base + sgn(side) * d


def mbar(side: str, t: int, o: float, best: float, worst: float, c: float, closed: bool = True) -> Bar:
    """A 1m bar from offsets in the trade's favour: best >= max(o, c) and worst <= min(o, c)."""
    fav, adv = at(side, best), at(side, worst)
    hi, lo = (fav, adv) if side == "long" else (adv, fav)
    return Bar(t=t, o=at(side, o), h=hi, l=lo, c=at(side, c), v=1.0, closed=closed)


def pbar(t: int, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(t=t, o=o, h=h, l=l, c=c, v=1.0)


def quiet_bar(side: str, t: int = T0) -> Bar:
    """A bar that leaves the stop alone and closes 0.5 in the trade's favour."""
    return mbar(side, t, 0.0, 1.0, -0.5, 0.5)


def span(side: str, a: float, b: float) -> tuple[float, float]:
    """(lo, hi) of a tick range given as two offsets in the trade's favour."""
    lo, hi = sorted((at(side, a), at(side, b)))
    return lo, hi


def utc(*args: int) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


def make_plan(side: str = "long", *, symbol: str = "BTC", fill: float = 100.0, stop: float | None = None,
              qty: float = 10.0, leverage: float = 10.0, planned_loss: float = 20.0, maker: bool = False,
              cost_usd: float = 1.5) -> Plan:
    stop = at(side, -2.0, fill) if stop is None else stop
    notional = qty * fill
    return Plan(symbol=symbol, side=side, leverage=leverage, margin=notional / leverage, notional=notional,
                qty=qty, fill=fill, stop=stop, stop_fill=stop * (1 - sgn(side) * SLIP),
                liq_price=risk.liquidation_price(side, fill, leverage, MMR.get(symbol, 0.01)), fees_est=1.0,
                planned_loss=planned_loss, r_dist=abs(fill - stop), cost_usd=cost_usd,
                cost_r=cost_usd / planned_loss, cap=25.0, basis="15m", maker=maker)


def make_setup(side: str = "long", *, symbol: str = "BTC", score: float = 72.0, kind: str = "breakout") -> Setup:
    return Setup(symbol=symbol, side=side, ts=float(T0), kind=kind, trigger_id=f"{symbol}-breakout-1",
                 score=score, entry=100.0, stop=at(side, -2.0), stops={"15m": at(side, -2.0)},
                 target=at(side, 6.0), level=at(side, -0.5), atr=1.0)


def make_broker(store=None, *, equity: float = 1000.0, costs: dict | None = None, variant: str = "base",
                clock=None) -> PerpsPaperBroker:
    return PerpsPaperBroker(variant, dict(COSTS if costs is None else costs), equity, dict(MMR), store=store,
                            clock=clock if clock is not None else (lambda: float(T0)))


def opened(side: str, store=None, *, ts: float = float(T0), symbol: str = "BTC", broker=None, plan=None, **kw):
    b = broker if broker is not None else make_broker(store)
    pos = b.open(plan if plan is not None else make_plan(side, symbol=symbol), make_setup(side, symbol=symbol),
                 ts, **kw)
    assert isinstance(pos, Position), pos
    return b, pos


class FakeStore:
    """A duck-typed PerpsStore: records every write (deep copies) and answers reads like the real one."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.rows: dict[str, Position] = {}
        self.pieces: dict[tuple[str, int], ClosedTrade] = {}
        self.fills: dict[str, dict] = {}
        self.funding: list[tuple] = []

    def _record(self, name: str, *args) -> None:
        self.calls.append((name, *copy.deepcopy(args)))

    def open_position(self, pos, fill):
        self._record("open_position", pos, fill)
        self.rows[pos.id] = copy.deepcopy(pos)
        self.fills[fill["id"]] = copy.deepcopy(fill)

    def update_position(self, pos):
        self._record("update_position", pos)
        self.rows[pos.id] = copy.deepcopy(pos)

    def close_position(self, trade, fill, remaining=None):
        self._record("close_position", trade, fill, remaining)
        assert remaining is None or remaining.id == trade.id
        self.pieces[(trade.id, trade.piece)] = copy.deepcopy(trade)
        self.fills[fill["id"]] = copy.deepcopy(fill)
        if remaining is not None and remaining.qty > 0:
            self.rows[trade.id] = copy.deepcopy(remaining)
        else:
            self.rows.pop(trade.id, None)

    def record_funding(self, ts, variant, position_id, symbol, rate, payment, pos, *, closed=None):
        """Like PerpsStore: the payment with the position, or with the liquidation it caused (`closed`, the
        piece and its fill), which deletes the row. The call is recorded with `closed` only when given."""
        args = (ts, variant, position_id, symbol, rate, payment, pos)
        self._record("record_funding", *args, *(() if closed is None else (closed,)))
        assert pos.id == position_id
        if closed is None:
            self.rows[pos.id] = copy.deepcopy(pos)
        else:
            trade, fill = closed
            assert trade.id == position_id
            self.pieces[(trade.id, trade.piece)] = copy.deepcopy(trade)
            self.fills[fill["id"]] = copy.deepcopy(fill)
            self.rows.pop(position_id, None)
        self.funding.append((ts, variant, position_id, symbol, rate, payment))

    def positions(self, variant=None):
        found = [copy.deepcopy(p) for p in self.rows.values()
                 if p.qty > 0 and (variant is None or p.variant == variant)]
        return sorted(found, key=lambda p: (p.opened_at, p.id))

    def trades(self, variant=None, since=None, until=None):
        found = [copy.deepcopy(t) for t in self.pieces.values()
                 if (variant is None or t.variant == variant) and (since is None or t.closed_at >= since)
                 and (until is None or t.closed_at < until)]
        return sorted(found, key=lambda t: (t.closed_at, t.piece, t.id))

    def realized(self, variant):
        return math.fsum(t.net for t in self.pieces.values() if t.variant == variant)

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]


class FailingStore(FakeStore):
    """Raises on one named write before recording it, like a full disk."""

    def __init__(self, fail: str | None = None) -> None:
        super().__init__()
        self.fail = fail

    def _guard(self, name: str) -> None:
        if self.fail == name:
            raise OSError("disk full")

    def open_position(self, pos, fill):
        self._guard("open_position")
        super().open_position(pos, fill)

    def update_position(self, pos):
        self._guard("update_position")
        super().update_position(pos)

    def close_position(self, trade, fill, remaining=None):
        self._guard("close_position")
        super().close_position(trade, fill, remaining)

    def record_funding(self, *args, **kwargs):
        self._guard("record_funding")
        super().record_funding(*args, **kwargs)


# ---------------------------------------------------------------------------------------------- #
# construction

def test_constructor_refuses_unusable_settings():
    good = dict(COSTS)
    with pytest.raises(ValueError):
        PerpsPaperBroker("", good, 1000.0, dict(MMR))
    for key, bad in (("taker_fee", -0.001), ("maker_fee", math.nan), ("stop_slippage_bps", -1.0),
                     ("overshoot_frac", 1.5), ("event_slip_mult", 0.5), ("funding", "yes")):
        with pytest.raises(ValueError):
            PerpsPaperBroker("base", {**good, key: bad}, 1000.0, dict(MMR))
    missing = dict(good)
    del missing["taker_fee"]
    with pytest.raises(ValueError):
        PerpsPaperBroker("base", missing, 1000.0, dict(MMR))
    for equity in (0.0, -5.0, math.inf, math.nan):
        with pytest.raises(ValueError):
            PerpsPaperBroker("base", good, equity, dict(MMR))
    for mmr in ({"BTC": 0.0}, {"BTC": 1.0}, {"BTC": math.nan}):
        with pytest.raises(ValueError):
            PerpsPaperBroker("base", good, 1000.0, mmr)
    with pytest.raises(ValueError):
        PerpsPaperBroker("base", good, 1000.0, dict(MMR), clock="now")


def test_constructor_starts_empty_and_keeps_its_own_copy_of_the_costs():
    costs = dict(COSTS)
    b = PerpsPaperBroker("base", costs, 1000.0, dict(MMR))
    costs["taker_fee"] = 0.5                         # a later edit to the caller's dict changes nothing
    assert b.positions == {} and b.realized == 0.0
    assert b.free_margin() == 1000.0 and b.day_net(float(T0), "UTC") == 0.0
    assert b.recent_positions() == [] and b.open_risk() == 0.0
    assert b.equity({}, float(T0), 60.0) == 1000.0
    _, pos = opened("long", broker=b)
    assert pos.fees_paid == pytest.approx(ENTRY_FEE)


# ---------------------------------------------------------------------------------------------- #
# open

@pytest.mark.parametrize("side", SIDES)
def test_open_builds_the_position_from_the_plan_and_the_setup(side):
    store = FakeStore()
    b = make_broker(store)
    plan, setup = make_plan(side), make_setup(side)
    ts = T0 + 30.5
    pos = b.open(plan, setup, ts, partial_px=at(side, 4.0), partial_pct=0.5, venue="binance")
    assert isinstance(pos, Position)
    assert b.positions == {"BTC": pos}
    assert pos.id == f"base-BTC-{int(ts * 1000)}"
    assert (pos.variant, pos.symbol, pos.side, pos.opened_at) == ("base", "BTC", side, ts)
    assert pos.entry == 100.0 and pos.qty == 10.0 and pos.qty0 == 10.0
    assert pos.leverage == 10.0 and pos.margin == pytest.approx(100.0)
    assert pos.stop == pos.initial_stop == at(side, -2.0) and pos.stop_reason == "stop_initial"
    assert pos.liq_price == pytest.approx(risk.liquidation_price(side, 100.0, 10.0, MMR["BTC"]))
    assert pos.r_usd == 20.0 and pos.r_dist == pytest.approx(2.0)
    assert pos.fees_paid == pytest.approx(ENTRY_FEE) and pos.funding_paid == 0.0 and pos.realized == 0.0
    assert pos.high_water == pos.low_water == 100.0
    assert pos.partial_px == at(side, 4.0) and pos.partial_pct == 0.5 and not pos.partial_done
    assert not (pos.breakeven_done or pos.trail_active or pos.flipped)
    assert (pos.score, pos.kind, pos.trigger_id, pos.venue) == (72.0, "breakout", "BTC-breakout-1", "binance")
    assert pos.funding_ts == 0.0 and pos.checked_t == 0
    assert pos.meta == {"cost_usd": 1.5, "cost_r": plan.cost_r, "cap": 25.0, "basis": "15m",
                        "level": setup.level, "target": setup.target, "maker": False, "notional": 1000.0}
    # one store call: the position with its entry fill
    assert store.names() == ["open_position"]
    _, saved, fill = store.calls[0]
    assert saved == pos
    assert set(fill) == FILL_KEYS
    assert fill["id"] == f"{pos.id}:0" and fill["ts"] == ts and fill["kind"] == "entry"
    assert (fill["variant"], fill["symbol"], fill["side"]) == ("base", "BTC", side)
    assert fill["px"] == 100.0 and fill["qty"] == 10.0 and fill["fee"] == pytest.approx(ENTRY_FEE)
    assert fill["reason"] == "breakout"


@pytest.mark.parametrize("side", SIDES)
def test_open_maker_entry_pays_the_maker_fee(side):
    b = make_broker()
    pos = b.open(make_plan(side, maker=True), make_setup(side), float(T0))
    assert pos.fees_paid == pytest.approx(1000.0 * MAKER)
    assert b.free_margin() == pytest.approx(1000.0 - 100.0 - 1000.0 * MAKER)
    assert pos.meta["maker"] is True and pos.meta["notional"] == 1000.0


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("maker", [False, True])
def test_every_piece_and_the_combined_row_carry_the_planned_notional_and_the_entry_type(side, maker):
    """The whole position's planned notional and whether its entry rested as a maker order ride on every
    piece (not the piece's share), so stats can charge the entry slippage once on what was planned."""
    store = FakeStore()
    b, _ = opened(side, store, plan=make_plan(side, qty=8.0, maker=maker))
    part = b.close("BTC", at(side, 1.0), float(T0 + 600), "manual", fraction=0.25)
    rest = b.close("BTC", at(side, 2.0), float(T0 + 900), "time")
    [row] = b.recent_positions()
    for trade in (part, rest, row, *store.trades()):
        assert trade.meta["notional"] == 800.0 and trade.meta["maker"] is maker
    assert row.meta["pieces"] == 2


@pytest.mark.parametrize("maker", [False, True])
def test_slippage_stress_reads_the_entry_the_broker_saved(maker):
    """stats charges the entry slippage once, on the planned notional, and none for a maker entry."""
    store = FakeStore()
    b, _ = opened("long", store, plan=make_plan("long", qty=8.0, maker=maker))
    b.close("BTC", 101.0, float(T0 + 600), "manual", fraction=0.5)
    b.close("BTC", 101.0, float(T0 + 900), "time")
    trades = store.trades()
    bps = COSTS["entry_slippage_bps"] / 1e4
    entry = 0.0 if maker else 800.0 * bps
    exits = 2 * 4.0 * 100.0 * bps                               # two market closes of 4 at the entry price
    net = math.fsum(t.net for t in trades)
    assert stats.slippage_stress(trades, COSTS, (2.0,)) == {2.0: pytest.approx(net - entry - exits)}


@pytest.mark.parametrize("side", SIDES)
def test_open_refuses_a_symbol_already_open(side):
    store = FakeStore()
    b, pos = opened(side, store)
    again = b.open(make_plan(side), make_setup(side), float(T0 + 60))
    assert isinstance(again, Reject) and again.code == "symbol_open" and "BTC" in again.reason
    assert b.positions == {"BTC": pos} and store.names() == ["open_position"]


@pytest.mark.parametrize("side", SIDES)
def test_open_refuses_when_margin_and_fee_exceed_free_margin(side):
    store = FakeStore()
    b = make_broker(store, equity=100.4)             # margin 100 + fee 0.50 does not fit
    out = b.open(make_plan(side), make_setup(side), float(T0))
    assert isinstance(out, Reject) and out.code == "margin" and "margin" in out.reason
    assert b.positions == {} and store.calls == []
    exact = make_broker(equity=100.5)                # exactly enough opens
    assert isinstance(exact.open(make_plan(side), make_setup(side), float(T0)), Position)


def test_open_margin_check_counts_what_open_positions_hold():
    b = make_broker(equity=1000.0)
    opened("long", broker=b)                         # holds 100 margin + 0.50 fee: 899.50 free
    big = make_plan("short", symbol="ETH", qty=90.0)  # margin 900 + fee 4.50
    out = b.open(big, make_setup("short", symbol="ETH"), float(T0))
    assert isinstance(out, Reject) and out.code == "margin"
    fits = make_plan("short", symbol="ETH", qty=89.0)  # margin 890 + fee 4.45
    assert isinstance(b.open(fits, make_setup("short", symbol="ETH"), float(T0)), Position)


@pytest.mark.parametrize("change", [
    {"fill": math.nan}, {"fill": 0.0}, {"qty": 0.0}, {"qty": -1.0}, {"margin": math.inf}, {"leverage": 0.5},
    {"planned_loss": 0.0}, {"stop": 101.0}, {"stop": 100.0}, {"notional": math.nan}, {"side": "flat"}])
def test_open_raises_for_a_plan_that_cannot_make_a_position(change):
    plan = make_plan("long")
    for key, value in change.items():
        setattr(plan, key, value)
    b = make_broker()
    with pytest.raises(ValueError):
        b.open(plan, make_setup("long"), float(T0))
    assert b.positions == {}


def test_open_raises_for_mismatched_or_unknown_inputs():
    b = make_broker()
    with pytest.raises(ValueError):
        b.open(make_plan("long"), make_setup("short"), float(T0))
    with pytest.raises(ValueError):
        b.open(make_plan("long", symbol="BTC"), make_setup("long", symbol="ETH"), float(T0))
    with pytest.raises(ValueError):                 # no maintenance margin is set for it
        b.open(make_plan("long", symbol="DOGE"), make_setup("long", symbol="DOGE"), float(T0))
    sol = make_plan("long", symbol="SOL")
    sol.leverage, sol.margin = 40.0, sol.notional / 40.0   # 40x needs a maintenance margin below 1/40; SOL's is 0.025
    with pytest.raises(ValueError):
        b.open(sol, make_setup("long", symbol="SOL"), float(T0))
    with pytest.raises(ValueError):
        b.open(make_plan("long"), make_setup("long"), math.nan)
    for px, pct in ((math.nan, 0.5), (0.0, 0.5), (-104.0, 0.5), (math.inf, 0.5), (104.0, 1.5), (104.0, -0.1),
                    (104.0, math.nan)):
        with pytest.raises(ValueError):
            b.open(make_plan("long"), make_setup("long"), float(T0), partial_px=px, partial_pct=pct)
    assert b.positions == {}


@pytest.mark.parametrize("side", SIDES)
def test_open_keeps_a_partial_target_the_fill_already_passed(side):
    # a level target the fill gapped past is kept as given; the next bar trades through it, so the partial
    # fills there with the maker fee (worst case: below the market for a long)
    b, pos = opened(side, partial_px=at(side, -0.5), partial_pct=0.5)
    assert pos.partial_px == at(side, -0.5)
    [t] = b.check_bar("BTC", mbar(side, T0, 0.0, 0.5, -0.2, 0.3), float(T0 + 60))
    assert t.reason == "partial" and t.exit == at(side, -0.5) and t.gross == pytest.approx(-2.5)
    assert pos.partial_done and pos.qty == pytest.approx(5.0)


def test_open_cleans_untrusted_text():
    setup = make_setup("long", kind="break\x1b[31mout")
    setup.trigger_id = "id\n" + "x" * 500
    pos = make_broker().open(make_plan("long"), setup, float(T0), venue="bin\x00ance\r\n" + "y" * 500)
    for text, limit in ((pos.venue, 64), (pos.kind, 32), (pos.trigger_id, 128)):
        assert 0 < len(text) <= limit and all(ch.isprintable() for ch in text)
    assert pos.venue.startswith("binance")


def test_open_unknown_score_is_kept_as_zero():
    pos = make_broker().open(make_plan("long"), make_setup("long", score=math.nan), float(T0))
    assert pos.score == 0.0


# ---------------------------------------------------------------------------------------------- #
# check_bar: the worst-case order

@pytest.mark.parametrize("side", SIDES)
def test_bar_opening_through_liquidation_is_a_liquidation(side):
    store = FakeStore()
    b, pos = opened(side, store)
    liq = pos.liq_price
    [t] = b.check_bar("BTC", mbar(side, T0, -9.5, -9.0, -10.0, -9.2), float(T0 + 60))
    assert t.reason == "liquidation" and t.exit == pytest.approx(liq)
    assert t.gross == pytest.approx(-100.0)          # the whole isolated margin is lost
    assert t.fees == pytest.approx(ENTRY_FEE)        # the entry fee only: no exit fee
    assert t.funding == 0.0 and t.net == pytest.approx(-100.0 - ENTRY_FEE)
    assert t.r_multiple == pytest.approx(t.net / 20.0)
    assert t.piece == 1 and not t.partial and t.closed_at == T0 + 60 and t.qty == pytest.approx(10.0)
    assert b.positions == {}
    name, trade, fill, remaining = store.calls[-1]
    assert name == "close_position" and remaining is None and trade == t
    assert set(fill) == FILL_KEYS and fill["kind"] == "liquidation" and fill["fee"] == 0.0
    assert fill["px"] == pytest.approx(liq) and fill["id"] == f"{pos.id}:1" and fill["reason"] == "liquidation"


@pytest.mark.parametrize("side", SIDES)
def test_bar_opening_exactly_at_liquidation_is_a_liquidation(side):
    b, pos = opened(side)
    liq = pos.liq_price
    [t] = b.check_bar("BTC", pbar(T0, liq, liq + 0.4, liq - 0.4, liq + 0.1), float(T0 + 60))
    assert t.reason == "liquidation" and t.exit == liq


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("in_event", [False, True])
def test_bar_opening_through_the_stop_fills_at_the_open_with_stop_slippage(side, in_event):
    store = FakeStore()
    b, _ = opened(side, store)
    [t] = b.check_bar("BTC", mbar(side, T0, -3.0, -2.5, -3.5, -3.2), float(T0 + 60), in_event=in_event)
    slip = SLIP * (EVENT if in_event else 1.0)
    fill = at(side, -3.0) * (1 - sgn(side) * slip)
    assert t.reason == "stop_initial" and t.exit == pytest.approx(fill)
    assert t.gross == pytest.approx(10.0 * sgn(side) * (fill - 100.0))
    assert t.fees == pytest.approx(ENTRY_FEE + 10.0 * fill * TAKER)
    assert t.net == pytest.approx(t.gross - t.fees) and t.r_multiple == pytest.approx(t.net / 20.0)
    fill_row = store.calls[-1][2]
    assert fill_row["kind"] == "exit" and fill_row["fee"] == pytest.approx(10.0 * fill * TAKER)
    assert fill_row["reason"] == "stop_initial"


@pytest.mark.parametrize("side", SIDES)
def test_bar_opening_exactly_at_the_stop_counts_as_through_it(side):
    b, _ = opened(side)
    [t] = b.check_bar("BTC", mbar(side, T0, -2.0, -1.0, -2.0, -1.5), float(T0 + 60))
    assert t.exit == pytest.approx(at(side, -2.0) * (1 - sgn(side) * SLIP))


@pytest.mark.parametrize("side", SIDES)
def test_bar_touching_the_stop_fills_deeper_the_deeper_it_runs(side):
    b, _ = opened(side)
    [t] = b.check_bar("BTC", mbar(side, T0, 0.5, 1.0, -3.0, -2.5), float(T0 + 60))
    stop = at(side, -2.0)
    assert t.exit == pytest.approx(stop - sgn(side) * max(SLIP * stop, OVER * 1.0))
    assert t.exit == pytest.approx(at(side, -2.3))   # 97.70 for the long, 102.30 for the short


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("in_event", [False, True])
def test_bar_just_touching_the_stop_fills_at_the_stop_with_slippage(side, in_event):
    b, _ = opened(side)
    [t] = b.check_bar("BTC", mbar(side, T0, 0.5, 1.0, -2.0, -1.0), float(T0 + 60), in_event=in_event)
    slip = SLIP * (EVENT if in_event else 1.0)
    assert t.exit == pytest.approx(at(side, -2.0) * (1 - sgn(side) * slip))
    assert t.reason == "stop_initial"


@pytest.mark.parametrize("side", SIDES)
def test_bar_short_of_the_stop_fills_nothing(side):
    store = FakeStore()
    b, _ = opened(side, store)
    assert b.check_bar("BTC", mbar(side, T0, 0.5, 1.0, -1.99, -1.0), float(T0 + 60)) == []
    assert "BTC" in b.positions and store.names() == ["open_position", "update_position"]


@pytest.mark.parametrize("side", SIDES)
def test_stop_fill_through_liquidation_from_the_open_is_a_liquidation(side):
    # 40x: liquidation sits 1.23-1.27 from the entry, the stop 1.0 from it
    b, pos = opened(side, plan=make_plan(side, leverage=40.0, stop=at(side, -1.0)))
    liq = pos.liq_price
    assert sgn(side) * (pos.stop - liq) > 0
    # the bar opens between the stop and liquidation, and the slipped fill lands through liquidation
    [t] = b.check_bar("BTC", mbar(side, T0, -1.22, -1.1, -1.3, -1.25), float(T0 + 60))
    assert t.reason == "liquidation" and t.exit == pytest.approx(liq)
    assert t.gross == pytest.approx(-25.0) and t.fees == pytest.approx(ENTRY_FEE)


@pytest.mark.parametrize("side", SIDES)
def test_deep_bar_whose_stop_fill_lands_through_liquidation_is_a_liquidation(side):
    b, pos = opened(side, plan=make_plan(side, leverage=40.0, stop=at(side, -1.0)))
    liq = pos.liq_price
    [t] = b.check_bar("BTC", mbar(side, T0, 0.5, 0.8, -3.0, -2.0), float(T0 + 60))   # fill 0.6 past the stop
    assert t.reason == "liquidation" and t.exit == pytest.approx(liq)


@pytest.mark.parametrize("side", SIDES)
def test_stop_fill_short_of_liquidation_stays_a_stop_fill(side):
    b, _ = opened(side, plan=make_plan(side, leverage=40.0, stop=at(side, -1.0)))
    [t] = b.check_bar("BTC", mbar(side, T0, 0.5, 0.8, -1.1, -1.0), float(T0 + 60))
    stop = at(side, -1.0)
    assert t.reason == "stop_initial"
    assert t.exit == pytest.approx(stop - sgn(side) * max(SLIP * stop, OVER * 0.1))


@pytest.mark.parametrize("side", SIDES)
def test_bar_trading_through_the_target_takes_the_partial_with_the_maker_fee(side):
    store = FakeStore()
    b, pos = opened(side, store, partial_px=at(side, 4.0), partial_pct=0.5)
    [t] = b.check_bar("BTC", mbar(side, T0, 0.5, 4.5, 0.0, 4.2), float(T0 + 60))
    target = at(side, 4.0)
    assert t.reason == "partial" and t.partial and t.piece == 1 and t.exit == target
    assert t.qty == pytest.approx(5.0) and t.margin == pytest.approx(50.0) and t.gross == pytest.approx(20.0)
    assert t.fees == pytest.approx(0.5 * ENTRY_FEE + 5.0 * target * MAKER)
    assert t.net == pytest.approx(20.0 - t.fees)
    assert t.r_multiple == pytest.approx(t.net / 10.0)           # one R of the closed half is 10
    assert pos.qty == pytest.approx(5.0) and pos.qty0 == 10.0 and pos.margin == pytest.approx(50.0)
    assert pos.fees_paid == pytest.approx(0.5 * ENTRY_FEE) and pos.partial_done
    assert pos.realized == pytest.approx(t.net)
    assert b.positions == {"BTC": pos} and b.realized == pytest.approx(t.net)
    name, trade, fill, remaining = store.calls[-1]
    assert name == "close_position" and trade == t and remaining == pos
    assert remaining.checked_t == T0 and remaining.partial_done
    assert fill["kind"] == "partial" and fill["fee"] == pytest.approx(5.0 * target * MAKER)
    assert fill["qty"] == pytest.approx(5.0) and fill["reason"] == "partial"


@pytest.mark.parametrize("side", SIDES)
def test_bar_only_reaching_the_target_takes_no_partial(side):
    b, pos = opened(side, partial_px=at(side, 4.0), partial_pct=0.5)
    assert b.check_bar("BTC", mbar(side, T0, 0.5, 4.0, 0.0, 3.5), float(T0 + 60)) == []
    assert not pos.partial_done and pos.qty == 10.0


@pytest.mark.parametrize("side", SIDES)
def test_bar_reaching_the_stop_and_the_target_takes_the_stop(side):
    b, _ = opened(side, partial_px=at(side, 4.0), partial_pct=0.5)
    [t] = b.check_bar("BTC", mbar(side, T0, 0.0, 4.5, -2.5, 1.0), float(T0 + 60))
    assert t.reason == "stop_initial" and not t.partial and b.positions == {}


@pytest.mark.parametrize("side", SIDES)
def test_partial_of_the_whole_position_is_a_take_profit(side):
    b, _ = opened(side, partial_px=at(side, 4.0), partial_pct=1.0)
    [t] = b.check_bar("BTC", mbar(side, T0, 0.5, 4.5, 0.0, 4.2), float(T0 + 60))
    assert t.reason == "take_profit" and not t.partial and t.qty == pytest.approx(10.0)
    assert t.fees == pytest.approx(ENTRY_FEE + 10.0 * at(side, 4.0) * MAKER)
    assert b.positions == {}


def test_partial_target_without_a_share_takes_nothing():
    b, pos = opened("long", partial_px=104.0, partial_pct=0.0)
    assert b.check_bar("BTC", mbar("long", T0, 0.5, 4.5, 0.0, 4.2), float(T0 + 60)) == []
    assert pos.qty == 10.0 and not pos.partial_done


@pytest.mark.parametrize("side", SIDES)
def test_stop_fill_carries_the_current_stop_reason(side):
    b, _ = opened(side)
    b.check_bar("BTC", mbar(side, T0, 0.0, 3.0, -0.5, 2.5), float(T0 + 60))
    assert b.apply("BTC", [Action("move_stop", "stop_trail", at(side, 1.0))], float(T0 + 60))
    [t] = b.check_bar("BTC", mbar(side, T0 + 60, 2.5, 2.6, 0.5, 0.8), float(T0 + 120))
    stop = at(side, 1.0)
    assert t.reason == "stop_trail"
    assert t.exit == pytest.approx(stop - sgn(side) * max(SLIP * stop, OVER * 0.5))
    assert t.net > 0


@pytest.mark.parametrize("side", SIDES)
def test_water_marks_take_the_exit_bar_before_the_fill(side):
    b, pos = opened(side)
    [t] = b.check_bar("BTC", mbar(side, T0, 0.5, 3.0, -3.0, -2.5), float(T0 + 60))
    assert t.mfe_r == pytest.approx(1.5) and t.mae_r == pytest.approx(-1.5)
    assert pos.high_water == at(side, 3.0) and pos.low_water == at(side, -3.0)


# ---------------------------------------------------------------------------------------------- #
# check_bar: replays, the fill minute and unusable bars

@pytest.mark.parametrize("side", SIDES)
def test_processed_bar_is_saved_with_checked_t_and_a_replay_changes_nothing(side):
    store = FakeStore()
    b, pos = opened(side, store)
    bar = mbar(side, T0, 0.0, 1.5, -1.0, 1.0)
    assert b.check_bar("BTC", bar, float(T0 + 60)) == []
    assert pos.checked_t == T0
    assert pos.high_water == at(side, 1.5) and pos.low_water == at(side, -1.0)
    assert store.names() == ["open_position", "update_position"] and store.calls[-1][1] == pos
    before = copy.deepcopy(pos)
    # the same minute again, even with prices through the stop, and an older minute: nothing happens
    assert b.check_bar("BTC", bar, float(T0 + 60)) == []
    assert b.check_bar("BTC", mbar(side, T0, 0.0, 1.0, -3.0, -2.5), float(T0 + 61)) == []
    assert b.check_bar("BTC", mbar(side, T0 - 60, 0.0, 1.0, -3.0, -2.5), float(T0 + 62)) == []
    assert pos == before and len(store.calls) == 2


@pytest.mark.parametrize("side", SIDES)
def test_live_fill_minute_is_left_to_the_ticks_after_the_fill(side):
    store = FakeStore()
    b, pos = opened(side, store, ts=T0 + 23.5)
    # the minute that holds the fill traded through the stop before the fill: only later ticks count
    assert b.check_bar("BTC", mbar(side, T0, 0.0, 0.5, -3.0, 0.2), float(T0 + 60)) == []
    assert pos.checked_t == 0 and pos.low_water == 100.0 and store.names() == ["open_position"]
    assert b.check_bar("BTC", mbar(side, T0 + 60, 0.2, 0.6, -0.4, 0.1), float(T0 + 120)) == []
    assert pos.checked_t == T0 + 60 and store.names() == ["open_position", "update_position"]


@pytest.mark.parametrize("bad", [
    Bar(t=T0, o=100.0, h=101.0, l=97.0, c=100.0, v=1.0, closed=False),    # still forming
    Bar(t=T0, o=math.nan, h=101.0, l=97.0, c=100.0, v=1.0),
    Bar(t=T0, o=100.0, h=math.inf, l=97.0, c=100.0, v=1.0),
    Bar(t=T0, o=100.0, h=99.0, l=97.0, c=100.0, v=1.0),                   # high below the open
    Bar(t=T0, o=100.0, h=101.0, l=-1.0, c=100.0, v=1.0),
    Bar(t=T0, o=100.0, h=101.0, l=100.5, c=100.0, v=1.0),                 # low above the close
    Bar(t=T0 + 30, o=100.0, h=101.0, l=97.0, c=100.0, v=1.0),             # not on a minute
    Bar(t=math.nan, o=100.0, h=101.0, l=97.0, c=100.0, v=1.0),
])
def test_unusable_bars_change_nothing(bad):
    store = FakeStore()
    b, pos = opened("long", store)
    before = copy.deepcopy(pos)
    assert b.check_bar("BTC", bad, float(T0 + 60)) == []
    assert b.check_bar("BTC", bad, float(T0 + 60), late=True) == []
    assert pos == before and store.names() == ["open_position"]


def test_check_bar_without_a_position_or_a_usable_time_does_nothing():
    assert make_broker().check_bar("BTC", quiet_bar("long"), float(T0 + 60)) == []
    store = FakeStore()
    b, pos = opened("long", store)
    assert b.check_bar("BTC", mbar("long", T0, 0.0, 1.0, -3.0, -2.5), math.nan) == []
    assert pos.qty == 10.0 and store.names() == ["open_position"]


# ---------------------------------------------------------------------------------------------- #
# late bars

def trailed(side: str, store=None):
    """A position whose stop trailed from -2 to -1 at T0 + 660, after a quiet minute ending then."""
    b, pos = opened(side, store)
    assert b.check_bar("BTC", quiet_bar(side, T0 + 600), float(T0 + 660)) == []
    assert b.apply("BTC", [Action("move_stop", "stop_trail", at(side, -1.0))], float(T0 + 660))
    return b, pos


@pytest.mark.parametrize("side", SIDES)
def test_late_bar_takes_the_stop_in_force_when_its_minute_began_and_marks_the_gap(side):
    store = FakeStore()
    b, pos = trailed(side, store)
    assert pos.stops == [[T0, at(side, -2.0), "stop_initial"], [T0 + 660, at(side, -1.0), "stop_trail"]]
    # a minute from the gap before the trail, between the first stop and the current one: no spurious close
    n = len(store.calls)
    assert b.check_bar("BTC", mbar(side, T0 + 120, 0.0, 0.5, -1.5, -0.2), float(T0 + 700), late=True) == []
    assert pos.qty == 10.0 and pos.low_water == at(side, -1.5) and store.names()[n:] == ["update_position"]
    # the same minute through the first stop closes at that stop, with its reason
    [t] = b.check_bar("BTC", mbar(side, T0 + 180, 0.0, 0.5, -2.5, -0.2), float(T0 + 701), late=True)
    stop = at(side, -2.0)
    assert t.reason == "stop_initial" and t.meta["late_gap"] is True and t.closed_at == T0 + 701
    assert t.exit == pytest.approx(stop - sgn(side) * max(SLIP * stop, OVER * 0.5))
    assert store.calls[-1][0] == "close_position" and store.calls[-1][1].meta["late_gap"] is True


@pytest.mark.parametrize("side", SIDES)
def test_late_bar_from_the_minute_the_trail_took_effect_takes_the_trailed_stop(side):
    b, _ = trailed(side)
    [t] = b.check_bar("BTC", mbar(side, T0 + 660, 0.0, 0.5, -1.5, -0.2), float(T0 + 760), late=True)
    stop = at(side, -1.0)
    assert t.reason == "stop_trail" and t.meta["late_gap"] is True
    assert t.exit == pytest.approx(stop - sgn(side) * max(SLIP * stop, OVER * 0.5))


@pytest.mark.parametrize("side", SIDES)
def test_a_stop_move_is_recorded_from_the_last_price_and_never_before_the_previous_row(side):
    b, pos = opened(side)
    b.check_bar("BTC", quiet_bar(side, T0 + 600), float(T0 + 660))
    assert b.apply("BTC", [Action("move_stop", "stop_breakeven", at(side, -1.5))], float(T0 + 600))
    assert pos.stops[-1] == [T0 + 660, at(side, -1.5), "stop_breakeven"]       # the last price's time wins
    b.check_tick("BTC", *span(side, 0.4, 0.6), float(T0 + 700))
    assert b.apply("BTC", [Action("move_stop", "stop_trail", at(side, -1.2))], float(T0 + 720))
    assert pos.stops[-1] == [T0 + 720, at(side, -1.2), "stop_trail"]
    assert [row[0] for row in pos.stops] == [T0, T0 + 660, T0 + 720]
    # a refused move (looser) records nothing
    assert not b.apply("BTC", [Action("move_stop", "stop_trail", at(side, -1.8))], float(T0 + 730))
    assert len(pos.stops) == 3


@pytest.mark.parametrize("side", SIDES)
def test_the_stop_history_keeps_its_newest_64_rows_and_an_older_late_minute_fills_nothing(side, caplog):
    store = FakeStore()
    b, pos = opened(side, store)
    for i in range(70):                                       # the stop tightens a little every minute
        t = T0 + 60 * (i + 1)
        b.check_bar("BTC", mbar(side, t, 0.0, 0.5, 0.0, 0.5), float(t + 60))
        assert b.apply("BTC", [Action("move_stop", "stop_trail", at(side, -2.0 + 0.01 * (i + 1)))], float(t + 60))
    assert len(pos.stops) == 64 and pos.stops[0][0] == T0 + 60 * 8 and pos.stops[-1][1] == pos.stop
    assert store.calls[-1][1].stops == pos.stops                              # saved with the position
    caplog.set_level(logging.WARNING, logger="ctmc.perps.paper")
    n = len(store.calls)
    # a minute before the oldest row kept: its stop is not known, so nothing fills, even far through
    assert b.check_bar("BTC", mbar(side, T0 + 120, 0.0, 0.5, -3.0, -2.5), float(T0 + 4300), late=True) == []
    assert pos.qty == 10.0 and pos.low_water == at(side, -3.0) and store.names()[n:] == ["update_position"]
    assert "is not known" in caplog.text
    # a minute the history covers is checked against its own stop
    [t] = b.check_bar("BTC", mbar(side, T0 + 60 * 9, 0.0, 0.5, -3.0, -2.5), float(T0 + 4301), late=True)
    stop = at(side, -1.92)                                    # moved at T0 + 540, when this minute began
    assert t.reason == "stop_trail" and t.exit == pytest.approx(stop - sgn(side) * max(SLIP * stop, OVER * 1.08))


@pytest.mark.parametrize("side", SIDES)
def test_a_position_saved_before_the_stop_history_existed(side):
    # unmoved: the stop was the initial stop from the open; moved: unknown, so a late bar fills nothing
    b, pos = opened(side)
    pos.stops = []
    [t] = b.check_bar("BTC", mbar(side, T0 + 120, 0.0, 0.5, -3.0, -2.5), float(T0 + 700), late=True)
    assert t.reason == "stop_initial"
    b, pos = trailed(side)
    pos.stops = []
    assert b.check_bar("BTC", mbar(side, T0 + 120, 0.0, 0.5, -3.0, -2.5), float(T0 + 700), late=True) == []
    assert pos.qty == 10.0
    # its next move starts a history from then: a later minute is known again, an earlier one is not
    b.check_bar("BTC", quiet_bar(side, T0 + 660), float(T0 + 720))
    assert b.apply("BTC", [Action("move_stop", "stop_trail", at(side, -0.9))], float(T0 + 720))
    assert pos.stops == [[T0 + 720, at(side, -0.9), "stop_trail"]]
    assert b.check_bar("BTC", mbar(side, T0 + 180, 0.0, 0.5, -3.0, -2.5), float(T0 + 800), late=True) == []
    [t] = b.check_bar("BTC", mbar(side, T0 + 720, 0.0, 0.5, -1.0, -0.95), float(T0 + 801), late=True)
    assert t.reason == "stop_trail"


@pytest.mark.parametrize("stops", [
    [[T0, 98.0, "stop_initial"], [T0 + 660, 97.5, "stop_trail"]],           # does not end at the current stop
    [[T0, 98.0, "stop_initial"], ["soon", 99.0, "stop_trail"]],              # an unreadable newest row
    [[T0 + 700, 98.0, "stop_initial"], [T0 + 660, 99.0, "stop_trail"]],     # out of order
    "not a list",
])
def test_a_stop_history_that_cannot_be_trusted_fills_nothing_before_its_trusted_rows(stops):
    b, pos = trailed("long")
    pos.stops = stops
    assert b.check_bar("BTC", mbar("long", T0 + 120, 0.0, 0.5, -3.0, -2.5), float(T0 + 700), late=True) == []
    assert pos.qty == 10.0


@pytest.mark.parametrize("side", SIDES)
def test_late_bar_keeps_checked_t_and_moves_only_the_low_water(side):
    store = FakeStore()
    b, pos = opened(side, store)
    b.check_bar("BTC", quiet_bar(side, T0 + 600), float(T0 + 660))
    n = len(store.calls)
    # a minute from the gap with a far better best price and a worse worst price than seen so far
    assert b.check_bar("BTC", mbar(side, T0 + 120, 0.0, 5.0, -1.2, 0.3), float(T0 + 700), late=True) == []
    assert pos.checked_t == T0 + 600
    assert pos.high_water == at(side, 1.0)           # a late bar never raises the best price
    assert pos.low_water == at(side, -1.2)
    assert store.names()[n:] == ["update_position"]
    # a late minute inside what is already known writes nothing
    assert b.check_bar("BTC", mbar(side, T0 + 180, 0.0, 0.5, -1.0, 0.2), float(T0 + 701), late=True) == []
    assert len(store.calls) == n + 1


@pytest.mark.parametrize("side", SIDES)
def test_late_bar_takes_no_partial(side):
    b, pos = opened(side, partial_px=at(side, 4.0), partial_pct=0.5)
    b.check_bar("BTC", quiet_bar(side, T0 + 600), float(T0 + 660))
    assert b.check_bar("BTC", mbar(side, T0 + 120, 0.0, 6.0, -0.5, 5.0), float(T0 + 700), late=True) == []
    assert not pos.partial_done and pos.qty == 10.0


@pytest.mark.parametrize("side", SIDES)
def test_late_bar_counts_from_the_minute_the_position_opened(side):
    store = FakeStore()
    b, _ = opened(side, store, ts=T0 + 23.5)
    assert b.check_bar("BTC", mbar(side, T0 - 60, 0.0, 0.5, -3.0, -2.5), float(T0 + 90), late=True) == []
    assert store.names() == ["open_position"]
    [t] = b.check_bar("BTC", mbar(side, T0, 0.0, 0.5, -3.0, -2.5), float(T0 + 90), late=True)
    assert t.reason == "stop_initial" and t.meta["late_gap"] is True


@pytest.mark.parametrize("side", SIDES)
def test_late_bar_opening_through_liquidation_liquidates_and_marks_the_gap(side):
    b, _ = opened(side)
    b.check_bar("BTC", quiet_bar(side, T0 + 600), float(T0 + 660))
    [t] = b.check_bar("BTC", mbar(side, T0 + 60, -9.5, -9.0, -10.0, -9.2), float(T0 + 700), late=True)
    assert t.reason == "liquidation" and t.meta["late_gap"] is True


# ---------------------------------------------------------------------------------------------- #
# check_tick

@pytest.mark.parametrize("side", SIDES)
def test_tick_touching_the_stop_fills_like_a_bar(side):
    store = FakeStore()
    b, _ = opened(side, store, ts=T0 + 5.0)
    lo, hi = span(side, -2.6, 0.4)
    [t] = b.check_tick("BTC", lo, hi, T0 + 9.0)
    stop = at(side, -2.0)
    assert t.reason == "stop_initial" and t.closed_at == T0 + 9.0
    assert t.exit == pytest.approx(stop - sgn(side) * max(SLIP * stop, OVER * 0.6))
    assert t.mfe_r == pytest.approx(0.2) and t.mae_r == pytest.approx(-1.3)
    assert store.names() == ["open_position", "close_position"]


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("in_event", [False, True])
def test_tick_just_touching_the_stop_fills_at_the_stop_with_slippage(side, in_event):
    b, _ = opened(side, ts=T0 + 5.0)
    lo, hi = span(side, -2.0, 0.4)
    [t] = b.check_tick("BTC", lo, hi, T0 + 9.0, in_event=in_event)
    slip = SLIP * (EVENT if in_event else 1.0)
    assert t.exit == pytest.approx(at(side, -2.0) * (1 - sgn(side) * slip))


@pytest.mark.parametrize("side", SIDES)
def test_tick_takes_the_partial_only_through_the_target(side):
    store = FakeStore()
    b, pos = opened(side, store, ts=T0 + 5.0, partial_px=at(side, 4.0), partial_pct=0.5)
    lo, hi = span(side, 3.0, 4.0)
    assert b.check_tick("BTC", lo, hi, T0 + 9.0) == []          # at the target is not through it
    lo, hi = span(side, 3.9, 4.01)
    [t] = b.check_tick("BTC", lo, hi, T0 + 10.0)
    assert t.reason == "partial" and t.exit == at(side, 4.0) and pos.partial_done
    assert store.names() == ["open_position", "close_position"]


@pytest.mark.parametrize("side", SIDES)
def test_tick_moves_the_water_marks_without_a_write(side):
    store = FakeStore()
    b, pos = opened(side, store, ts=T0 + 5.0)
    lo, hi = span(side, -1.0, 1.5)
    assert b.check_tick("BTC", lo, hi, T0 + 9.0) == []
    assert pos.high_water == at(side, 1.5) and pos.low_water == at(side, -1.0)
    assert store.names() == ["open_position"]


@pytest.mark.parametrize("side", SIDES)
def test_ticks_before_the_fill_or_unusable_change_nothing(side):
    b, pos = opened(side, ts=T0 + 5.0)
    before = copy.deepcopy(pos)
    lo, hi = span(side, -3.0, 1.0)
    assert b.check_tick("BTC", lo, hi, T0 + 4.0) == []
    for args in ((hi, lo, T0 + 9.0), (math.nan, hi, T0 + 9.0), (lo, math.inf, T0 + 9.0), (-1.0, hi, T0 + 9.0),
                 (lo, hi, math.nan)):
        assert b.check_tick("BTC", *args) == []
    assert pos == before
    assert make_broker().check_tick("BTC", 99.0, 101.0, float(T0)) == []


@pytest.mark.parametrize("side", SIDES)
def test_tick_partial_then_the_bar_backstop_takes_no_second_partial(side):
    store = FakeStore()
    b, pos = opened(side, store, ts=T0 + 10.0, partial_px=at(side, 4.0), partial_pct=0.5)
    lo, hi = span(side, 3.0, 4.2)
    [p] = b.check_tick("BTC", lo, hi, T0 + 75.0)
    assert p.reason == "partial" and p.piece == 1
    # the closed 1m bar of that minute trades through the target again: the backstop takes nothing
    assert b.check_bar("BTC", mbar(side, T0 + 60, 0.5, 4.5, 0.0, 4.1), float(T0 + 120)) == []
    assert pos.partial_done and pos.qty == pytest.approx(5.0)
    # a tick stops the rest out; the bar of that minute finds nothing left to close
    lo, hi = span(side, -2.5, 1.0)
    [st] = b.check_tick("BTC", lo, hi, T0 + 130.0)
    assert st.reason == "stop_initial" and st.piece == 2 and st.qty == pytest.approx(5.0)
    assert b.check_bar("BTC", mbar(side, T0 + 120, 1.0, 1.0, -2.5, -2.0), float(T0 + 180)) == []
    assert b.positions == {}
    assert store.names() == ["open_position", "close_position", "update_position", "close_position"]


# ---------------------------------------------------------------------------------------------- #
# check_liquidation

@pytest.mark.parametrize("side", SIDES)
def test_mark_at_or_through_liquidation_liquidates_at_the_liquidation_price(side):
    store = FakeStore()
    b, pos = opened(side, store)
    liq = pos.liq_price
    assert b.check_liquidation("BTC", liq + sgn(side) * 0.01, float(T0 + 30)) is None
    assert store.names() == ["open_position"]
    t = b.check_liquidation("BTC", liq, float(T0 + 31))
    assert t is not None and t.reason == "liquidation" and t.exit == liq and t.closed_at == T0 + 31
    assert t.gross == pytest.approx(-100.0) and t.fees == pytest.approx(ENTRY_FEE) and t.funding == 0.0
    assert b.positions == {}
    fill = store.calls[-1][2]
    assert fill["kind"] == "liquidation" and fill["fee"] == 0.0 and fill["px"] == liq


@pytest.mark.parametrize("side", SIDES)
def test_mark_far_through_liquidation_still_exits_at_the_liquidation_price(side):
    b, pos = opened(side)
    t = b.check_liquidation("BTC", at(side, -20.0), float(T0 + 30))
    assert t.exit == pos.liq_price and t.mae_r == pytest.approx(-10.0)


@pytest.mark.parametrize("side", SIDES)
def test_liquidation_after_a_partial_loses_the_margin_left_and_charges_funding_as_paid(side):
    b, pos = opened(side, partial_px=at(side, 4.0), partial_pct=0.5)
    b.check_bar("BTC", mbar(side, T0, 0.5, 4.5, 0.0, 4.2), float(T0 + 60))
    pay, _ = b.settle_funding("BTC", 0.001 * sgn(side), 8.0, at(side, 4.0), float(T0 + 3600))
    assert pay > 0
    margin, fees, funding, liq = pos.margin, pos.fees_paid, pos.funding_paid, pos.liq_price
    t = b.check_liquidation("BTC", liq, float(T0 + 4000))
    assert t.piece == 2 and t.qty == pytest.approx(5.0)
    assert t.gross == pytest.approx(-margin) and t.fees == pytest.approx(fees)
    assert t.funding == pytest.approx(funding) and t.net == pytest.approx(-margin - fees - funding)
    assert t.r_multiple == pytest.approx(t.net / 10.0)


def test_unusable_or_early_marks_are_ignored():
    b, pos = opened("long", ts=float(T0 + 60))
    for mark, ts in ((math.nan, T0 + 90.0), (0.0, T0 + 90.0), (-5.0, T0 + 90.0), (50.0, math.nan),
                     (50.0, T0 + 30.0)):
        assert b.check_liquidation("BTC", mark, ts) is None
    assert b.positions == {"BTC": pos}
    assert make_broker().check_liquidation("BTC", 50.0, float(T0)) is None


# ---------------------------------------------------------------------------------------------- #
# close

@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("maker", [False, True])
def test_close_of_the_whole_position(side, maker):
    store = FakeStore()
    b, pos = opened(side, store)
    px = at(side, 3.0)
    t = b.close("BTC", px, float(T0 + 900), "time", maker=maker)
    rate = MAKER if maker else TAKER
    assert t.reason == "time" and t.exit == px and t.qty == pytest.approx(10.0)
    assert t.gross == pytest.approx(30.0) and t.fees == pytest.approx(ENTRY_FEE + 10.0 * px * rate)
    assert t.funding == 0.0 and t.net == pytest.approx(30.0 - t.fees)
    assert t.r_multiple == pytest.approx(t.net / 20.0)
    assert t.piece == 1 and not t.partial and t.closed_at == T0 + 900 and t.opened_at == T0
    assert (t.id, t.variant, t.symbol, t.side) == (pos.id, "base", "BTC", side)
    assert (t.score, t.kind, t.trigger_id) == (72.0, "breakout", "BTC-breakout-1")
    assert t.meta["r_usd"] == 20.0 and t.meta["cost_usd"] == 1.5
    assert t.entry == 100.0 and t.leverage == 10.0 and t.margin == pytest.approx(100.0)
    assert b.positions == {} and b.realized == pytest.approx(t.net)
    name, trade, fill, remaining = store.calls[-1]
    assert name == "close_position" and trade == t and remaining is None
    assert set(fill) == FILL_KEYS
    assert (fill["id"], fill["ts"], fill["variant"], fill["symbol"], fill["side"], fill["kind"], fill["reason"]) \
        == (f"{pos.id}:1", T0 + 900, "base", "BTC", side, "exit", "time")
    assert fill["px"] == px and fill["qty"] == pytest.approx(10.0) and fill["fee"] == pytest.approx(10.0 * px * rate)


@pytest.mark.parametrize("side", SIDES)
def test_close_of_a_part_keeps_the_rest_and_numbers_the_pieces(side):
    store = FakeStore()
    b, pos = opened(side, store)
    b.settle_funding("BTC", 0.0001 * sgn(side), 8.0, 100.0, float(T0 + 600))   # pays 0.10
    first = b.close("BTC", at(side, 2.0), float(T0 + 900), "manual", fraction=0.25)
    assert first.partial and first.piece == 1 and first.qty == pytest.approx(2.5)
    assert first.gross == pytest.approx(5.0) and first.margin == pytest.approx(0.25 * 99.9)
    assert first.fees == pytest.approx(0.25 * ENTRY_FEE + 2.5 * at(side, 2.0) * TAKER)
    assert first.funding == pytest.approx(0.025)
    assert first.r_multiple == pytest.approx(first.net / 5.0)
    assert pos.qty == pytest.approx(7.5) and pos.qty0 == 10.0 and pos.margin == pytest.approx(0.75 * 99.9)
    assert pos.fees_paid == pytest.approx(0.75 * ENTRY_FEE) and pos.funding_paid == pytest.approx(0.075)
    assert pos.realized == pytest.approx(first.net) and not pos.partial_done
    assert store.calls[-1][3] == pos and store.calls[-1][2]["kind"] == "partial"
    second = b.close("BTC", at(side, 1.0), float(T0 + 960), "time")
    assert second.piece == 2 and not second.partial and second.qty == pytest.approx(7.5)
    assert second.funding == pytest.approx(0.075) and second.fees == pytest.approx(
        0.75 * ENTRY_FEE + 7.5 * at(side, 1.0) * TAKER)
    assert store.calls[-1][2]["id"] == f"{pos.id}:2" and store.calls[-1][3] is None
    assert b.realized == pytest.approx(first.net + second.net) and b.positions == {}


def test_close_with_the_partial_reason_marks_the_partial_done():
    b, pos = opened("long", partial_px=104.0, partial_pct=0.5)
    b.close("BTC", 103.0, float(T0 + 60), "partial", fraction=0.5)
    assert pos.partial_done
    assert b.check_bar("BTC", mbar("long", T0 + 60, 3.0, 5.0, 2.5, 4.5), float(T0 + 120)) == []
    assert pos.qty == pytest.approx(5.0)


def test_close_refuses_what_it_cannot_do():
    b = make_broker()
    with pytest.raises(ValueError, match="no open BTC position"):
        b.close("BTC", 100.0, float(T0), "manual")
    _, pos = opened("long", broker=b)
    for args in ((math.nan, float(T0), "manual"), (0.0, float(T0), "manual"), (100.0, math.nan, "manual"),
                 (100.0, float(T0), "bogus"), (100.0, float(T0), "liquidation")):
        with pytest.raises(ValueError):
            b.close("BTC", *args)
    for fraction in (0.0, -0.5, 1.5, math.nan):
        with pytest.raises(ValueError):
            b.close("BTC", 100.0, float(T0), "manual", fraction=fraction)
    assert b.positions == {"BTC": pos} and pos.qty == 10.0


@pytest.mark.parametrize("side", SIDES)
def test_close_adds_the_callers_extra_meta_to_its_piece(side):
    """The engine marks a close it could not check (meta={"gap_unreplayable": True}): the keys land in that
    piece's meta, are saved with it and reach the combined row; the next piece does not repeat them."""
    store = FakeStore()
    b, pos = opened(side, store)
    part = b.close("BTC", at(side, 1.0), float(T0 + 600), "risk_off", fraction=0.5,
                   meta={"gap_unreplayable": True})
    assert part.meta["gap_unreplayable"] is True and part.meta["r_usd"] == 20.0
    assert store.pieces[(pos.id, 1)] == part and store.calls[-1][1].meta["gap_unreplayable"] is True
    rest = b.close("BTC", at(side, 1.0), float(T0 + 660), "manual")
    assert "gap_unreplayable" not in rest.meta
    [row] = b.recent_positions()
    assert row.meta["gap_unreplayable"] is True and row.meta["pieces"] == 2


def test_close_meta_is_cleaned_like_untrusted_text_and_never_replaces_what_the_broker_owns(caplog):
    plain_book, _ = opened("long", venue="paper")
    plain = plain_book.close("BTC", 101.0, float(T0 + 600), "risk_off")
    b, _ = opened("long", venue="paper")
    owned = {"r_usd": 999.0, "cost_usd": -1.0, "cost_r": 9.0, "cap": 0.0, "basis": "1m", "maker": True,
             "notional": 1.0, "venue": "elsewhere", "event_protect": True, "late_gap": True,
             "funding_exhausted": True, "pieces": 99}
    extra = {"gap_unreplayable": True, "note": "held\x00 over\n the gap " + "x" * 500, "count": 3, "ratio": 0.25,
             "none": None, "nan": math.nan, "huge": 10 ** 400, "nested": {"a": 1}, "listed": [1, 2],
             "k" * 50: "a long key", "\x07": "a key that is empty once cleaned", 7: "a key that is not text",
             **owned}
    with caplog.at_level(logging.WARNING, logger="ctmc.perps.paper"):
        t = b.close("BTC", 101.0, float(T0 + 600), "risk_off", meta=extra)
    note = ("held over the gap " + "x" * 500)[:200]
    assert t.meta == {**plain.meta, "gap_unreplayable": True, "note": note, "count": 3.0, "ratio": 0.25,
                      "none": None, "k" * 32: "a long key"}
    assert all(key in caplog.text for key in owned)            # the dropped broker keys are named


def test_close_keeps_at_most_sixteen_extra_keys_and_refuses_meta_that_is_not_a_mapping():
    b, pos = opened("long")
    t = b.close("BTC", 101.0, float(T0 + 600), "manual", fraction=0.5,
                meta={f"key{i:02d}": i for i in range(40)})
    assert [key for key in t.meta if key.startswith("key")] == [f"key{i:02d}" for i in range(16)]
    for bad in ("gap_unreplayable", [("gap_unreplayable", True)], True, 1.0):
        with pytest.raises(ValueError, match="meta"):
            b.close("BTC", 101.0, float(T0 + 660), "manual", meta=bad)
    assert b.positions == {"BTC": pos} and pos.qty == pytest.approx(5.0) and b.realized == pytest.approx(t.net)


# ---------------------------------------------------------------------------------------------- #
# apply

@pytest.mark.parametrize("side", SIDES)
def test_apply_moves_the_stop_tighter_and_saves_once(side):
    store = FakeStore()
    b, pos = opened(side, store)
    b.check_bar("BTC", quiet_bar(side), float(T0 + 60))
    n = len(store.calls)
    assert b.apply("BTC", [Action("move_stop", "stop_breakeven", at(side, -1.0)),
                           Action("flag", "stop_breakeven")], float(T0 + 60)) is True
    assert pos.stop == at(side, -1.0) and pos.stop_reason == "stop_breakeven" and pos.breakeven_done
    assert not pos.trail_active and pos.initial_stop == at(side, -2.0)
    assert store.names()[n:] == ["update_position"] and store.calls[-1][1] == pos


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("target", [-2.5, -2.0, 0.5, 0.6])   # looser, equal, at the last price, beyond it
def test_apply_ignores_a_looser_stop_or_one_at_or_past_the_last_price(side, target):
    store = FakeStore()
    b, pos = opened(side, store)
    b.check_bar("BTC", quiet_bar(side), float(T0 + 60))
    n = len(store.calls)
    assert b.apply("BTC", [Action("move_stop", "stop_trail", at(side, target))], float(T0 + 60)) is False
    assert pos.stop == at(side, -2.0) and pos.stop_reason == "stop_initial" and not pos.trail_active
    assert len(store.calls) == n


@pytest.mark.parametrize("side", SIDES)
def test_apply_trail_move_sets_trail_active(side):
    b, pos = opened(side)
    b.check_bar("BTC", quiet_bar(side), float(T0 + 60))
    assert b.apply("BTC", [Action("move_stop", "stop_trail", at(side, 0.2))], float(T0 + 60))
    assert pos.trail_active and pos.stop_reason == "stop_trail" and pos.stop == at(side, 0.2)


@pytest.mark.parametrize("side", SIDES)
def test_apply_flip_move_carries_its_reason_without_starting_a_trail(side):
    b, pos = opened(side)
    b.check_bar("BTC", quiet_bar(side), float(T0 + 60))
    assert b.apply("BTC", [Action("move_stop", "trend_flip", at(side, -0.5)), Action("flag", "trend_flip")],
                   float(T0 + 60))
    assert pos.stop_reason == "trend_flip" and pos.flipped and not pos.trail_active
    [t] = b.check_bar("BTC", mbar(side, T0 + 60, 0.5, 0.6, -0.5, -0.4), float(T0 + 120))
    assert t.reason == "trend_flip"


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("d", [0.0, 0.3])                       # at the entry, beyond it
def test_apply_flip_move_at_or_beyond_the_entry_starts_the_trail(side, d):
    store = FakeStore()
    b, pos = opened(side, store)
    b.check_bar("BTC", quiet_bar(side), float(T0 + 60))
    assert b.apply("BTC", [Action("move_stop", "trend_flip", at(side, d)), Action("flag", "trend_flip")],
                   float(T0 + 60))
    assert pos.stop == at(side, d) and pos.stop_reason == "trend_flip" and pos.flipped and pos.trail_active
    assert store.calls[-1][0] == "update_position" and store.calls[-1][1].trail_active


def exit_manager() -> ExitManager:
    return ExitManager(variant_config(PCFG, "base")["exits"], dict(COSTS))


def hold_check(b: PerpsPaperBroker, em: ExitManager, side: str, hours: float, o: float, c: float) -> list[Action]:
    """The minute that ends `hours` after the open: the broker checks it, then the exit manager reads it
    with no inputs (no ATR, swing, trend or event), so only its closes can answer."""
    t = T0 + int(hours * 3600) - 60
    bar = mbar(side, t, o, max(o, c) + 0.1, min(o, c) - 0.1, c)
    assert b.check_bar("BTC", bar, float(t + 60)) == []
    return em.on_bar_close(b.positions["BTC"], bar, ExitInputs(), float(t + 60))


@pytest.mark.parametrize("side", SIDES)
def test_a_flip_that_locks_in_a_winner_earns_the_long_hold_and_a_flip_on_a_loser_does_not(side):
    """The base book holds an unproven position 4 hours and a proven one 12. A trend flip whose stop sits
    beyond the entry has proven the trade (the same as a trail there); one that only tightens a losing
    stop has not."""
    em, s = exit_manager(), sgn(side)
    winner, pos = opened(side)
    bar = mbar(side, T0, 0.0, 4.0, -0.2, 3.5)                   # 2 R in favour, then the 1h trend turns
    assert winner.check_bar("BTC", bar, float(T0 + 60)) == []
    acts = em.on_bar_close(pos, bar, ExitInputs(atr={"15m": 1.0}, trend_1h=-s), float(T0 + 60))
    assert acts == [Action("move_stop", "trend_flip", at(side, 2.0)), Action("flag", "trend_flip")]
    assert winner.apply("BTC", acts, float(T0 + 60))
    assert pos.trail_active and pos.flipped and not pos.breakeven_done
    assert hold_check(winner, em, side, 4, 3.0, 3.2) == []      # proven: past the 4 hour limit
    assert hold_check(winner, em, side, 11, 3.0, 3.2) == []
    [close] = hold_check(winner, em, side, 12, 3.0, 3.2)
    assert (close.kind, close.reason) == ("close", "time")
    t = winner.close("BTC", close.price, float(T0 + 12 * 3600), close.reason)
    assert t.reason == "time" and t.net > 0 and winner.positions == {}

    loser, pos = opened(side)
    bar = mbar(side, T0, 0.0, 0.4, -0.5, -0.2)
    assert loser.check_bar("BTC", bar, float(T0 + 60)) == []
    acts = em.on_bar_close(pos, bar, ExitInputs(atr={"15m": 0.5}, trend_1h=-s), float(T0 + 60))
    assert acts == [Action("move_stop", "trend_flip", at(side, -1.7)), Action("flag", "trend_flip")]
    assert loser.apply("BTC", acts, float(T0 + 60))
    assert pos.stop == at(side, -1.7) and pos.flipped and not pos.trail_active
    assert hold_check(loser, em, side, 3, -0.3, -0.2) == []
    [close] = hold_check(loser, em, side, 4, -0.3, -0.2)        # unproven: out at the 4 hour limit
    assert (close.kind, close.reason) == ("close", "time")


@pytest.mark.parametrize("side", SIDES)
def test_apply_judges_a_move_against_the_adverse_extreme_of_the_newest_tick(side):
    b, pos = opened(side)
    b.check_bar("BTC", quiet_bar(side), float(T0 + 60))
    lo, hi = span(side, -0.8, 1.0)
    b.check_tick("BTC", lo, hi, T0 + 65.0)                      # newer than the bar's close at T0 + 60
    assert not b.apply("BTC", [Action("move_stop", "stop_trail", at(side, -0.7))], float(T0 + 65))
    assert b.apply("BTC", [Action("move_stop", "stop_trail", at(side, -0.9))], float(T0 + 65))
    assert pos.stop == at(side, -0.9)


@pytest.mark.parametrize("side", SIDES)
def test_apply_uses_the_newest_price_the_broker_checked(side):
    b, pos = opened(side, ts=T0 + 5.0)
    lo, hi = span(side, -0.8, 1.0)
    b.check_tick("BTC", lo, hi, T0 + 50.0)
    b.check_bar("BTC", quiet_bar(side, T0 + 60), float(T0 + 120))   # closes at T0 + 120, after the tick
    assert b.apply("BTC", [Action("move_stop", "stop_trail", at(side, 0.3))], float(T0 + 120))
    assert pos.stop == at(side, 0.3)


@pytest.mark.parametrize("side", SIDES)
def test_apply_refuses_moves_before_any_price_was_checked(side):
    store = FakeStore()
    b, pos = opened(side, store)
    assert not b.apply("BTC", [Action("move_stop", "stop_trail", at(side, -1.0))], float(T0))
    assert pos.stop == at(side, -2.0) and store.names() == ["open_position"]


@pytest.mark.parametrize("side", SIDES)
def test_apply_flags(side):
    store = FakeStore()
    b, pos = opened(side, store)
    assert b.apply("BTC", [Action("flag", "trend_flip")], float(T0)) and pos.flipped
    assert b.apply("BTC", [Action("flag", "event_protect")], float(T0))
    assert pos.meta["event_protect"] is True and not pos.breakeven_done
    assert b.apply("BTC", [Action("flag", "stop_breakeven")], float(T0)) and pos.breakeven_done
    assert store.names() == ["open_position"] + ["update_position"] * 3
    # the same flags again change nothing and write nothing
    assert not b.apply("BTC", [Action("flag", "trend_flip"), Action("flag", "stop_breakeven"),
                               Action("flag", "event_protect")], float(T0))
    assert len(store.calls) == 4


@pytest.mark.parametrize("side", SIDES)
def test_apply_drops_the_breakeven_and_protect_flags_when_their_move_is_refused(side):
    b, pos = opened(side)
    b.check_bar("BTC", quiet_bar(side), float(T0 + 60))
    acts = [Action("move_stop", "stop_breakeven", at(side, 0.7)), Action("flag", "event_protect"),
            Action("flag", "stop_breakeven"), Action("flag", "trend_flip")]
    assert b.apply("BTC", acts, float(T0 + 60))                 # the flip still counts
    assert pos.flipped and not pos.breakeven_done and "event_protect" not in pos.meta
    assert pos.stop == at(side, -2.0)


@pytest.mark.parametrize("side", SIDES)
def test_apply_leaves_close_actions_to_the_book(side):
    store = FakeStore()
    b, pos = opened(side, store)
    assert not b.apply("BTC", [Action("close", "time", 100.0)], float(T0))
    assert b.positions == {"BTC": pos} and store.names() == ["open_position"]


def test_apply_refuses_actions_it_does_not_know_and_ignores_unusable_prices():
    b, pos = opened("long")
    b.check_bar("BTC", quiet_bar("long"), float(T0 + 60))
    for bad in ([Action("teleport", "stop_trail", 99.0)], [Action("move_stop", "time", 99.0)],
                [Action("flag", "lucky")], [Action("move_stop", "stop_trail", 99.0), Action("flag", "lucky")]):
        with pytest.raises(ValueError):
            b.apply("BTC", bad, float(T0 + 60))
    assert pos.stop == 98.0
    for price in (None, math.nan, -1.0):
        assert not b.apply("BTC", [Action("move_stop", "stop_trail", price)], float(T0 + 60))
    assert pos.stop == 98.0
    assert make_broker().apply("BTC", [Action("flag", "trend_flip")], float(T0)) is False


# ---------------------------------------------------------------------------------------------- #
# funding

@pytest.mark.parametrize("side", SIDES)
def test_funding_payment_moves_margin_and_liquidation_and_is_saved_with_its_time(side):
    store = FakeStore()
    b, pos = opened(side, store)
    s = sgn(side)
    old_liq = pos.liq_price
    pay, gone = b.settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0 + 3600))
    assert pay == pytest.approx(0.1 * s) and gone is None        # longs pay positive funding, shorts receive it
    assert pos.funding_paid == pytest.approx(0.1 * s) and pos.margin == pytest.approx(100.0 - 0.1 * s)
    assert pos.funding_ts == T0 + 3600
    assert pos.liq_price == pytest.approx(
        risk.liquidation_price(side, 100.0, 10.0, MMR["BTC"], margin=pos.margin, qty=10.0))
    assert (pos.liq_price - old_liq) * s * pay > 0              # paid: closer to the entry; received: further
    name, ts, variant, position_id, symbol, rate, payment, saved = store.calls[-1]
    assert name == "record_funding" and store.names() == ["open_position", "record_funding"]
    assert (ts, variant, position_id, symbol, rate) == (T0 + 3600, "base", pos.id, "BTC", 0.0001)
    assert payment == pytest.approx(pay) and saved == pos and saved.funding_ts == T0 + 3600


@pytest.mark.parametrize("side", SIDES)
def test_the_same_settlement_twice_pays_once(side):
    store = FakeStore()
    b, pos = opened(side, store)
    pay, _ = b.settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0 + 3600))
    n = len(store.calls)
    assert b.settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0 + 3600)) == (0.0, None)
    assert b.settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0 + 1800)) == (0.0, None)   # older than the last
    assert len(store.calls) == n and pos.funding_paid == pytest.approx(pay)


@pytest.mark.parametrize("side", SIDES)
def test_a_settlement_at_or_before_the_open_is_not_paid(side):
    store = FakeStore()
    b, pos = opened(side, store, ts=float(T0 + 3600))
    assert b.settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0 + 3600)) == (0.0, None)
    assert b.settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0)) == (0.0, None)
    assert pos.funding_paid == 0.0 and store.names() == ["open_position"]
    pay, _ = b.settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0 + 3601))
    assert pay == pytest.approx(0.1 * sgn(side))


def test_unusable_or_switched_off_funding_pays_nothing():
    b, pos = opened("long")
    for rate, mark, ts in ((math.nan, 100.0, T0 + 60.0), (0.0001, 0.0, T0 + 60.0), (0.0001, math.inf, T0 + 60.0),
                           (0.0001, 100.0, math.nan), (math.inf, 100.0, T0 + 60.0)):
        assert b.settle_funding("BTC", rate, 8.0, mark, ts) == (0.0, None)
    assert pos.funding_paid == 0.0 and pos.funding_ts == 0.0
    off = make_broker(costs={**COSTS, "funding": False})
    _, other = opened("long", broker=off)
    assert off.settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0 + 60)) == (0.0, None)
    assert other.funding_paid == 0.0
    assert make_broker().settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0 + 60)) == (0.0, None)


@pytest.mark.parametrize("side", SIDES)
def test_funding_that_eats_the_margin_is_a_liquidation_at_the_settlement_mark(side):
    store = FakeStore()
    b, pos = opened(side, store)
    rate = 0.11 * sgn(side)
    pay, t = b.settle_funding("BTC", rate, 8.0, 100.0, float(T0 + 3600))
    assert pay == pytest.approx(110.0)
    assert t is not None and t.reason == "liquidation" and t.exit == 100.0 and t.closed_at == T0 + 3600
    assert t.funding == pytest.approx(110.0) and t.gross == pytest.approx(10.0)   # minus the margin left (-10)
    assert t.net == pytest.approx(-100.0 - ENTRY_FEE)          # the posted margin and the entry fee are lost
    assert t.meta["funding_exhausted"] is True and t.piece == 1 and not t.partial
    assert b.positions == {} and b.realized == t.net
    # the payment and the liquidation it caused reach the store in one call (one transaction)
    assert store.names() == ["open_position", "record_funding"]
    _, ts, variant, position_id, symbol, paid_rate, payment, saved, (trade, fill) = store.calls[-1]
    assert (ts, variant, position_id, symbol, paid_rate) == (T0 + 3600, "base", pos.id, "BTC", rate)
    assert payment == pay and saved.id == pos.id and trade == t
    assert set(fill) == FILL_KEYS and (fill["id"], fill["ts"], fill["kind"], fill["reason"]) == (
        f"{pos.id}:1", T0 + 3600, "liquidation", "liquidation")
    assert fill["px"] == 100.0 and fill["qty"] == pytest.approx(10.0) and fill["fee"] == 0.0
    assert store.rows == {} and store.funding == [(T0 + 3600, "base", pos.id, "BTC", rate, pay)]
    alone, _ = opened(side)                                     # a book without a store ends the same
    assert alone.settle_funding("BTC", rate, 8.0, 100.0, float(T0 + 3600)) == (pay, t)


@pytest.mark.parametrize("side", SIDES)
def test_a_failed_funding_liquidation_write_saves_nothing_and_the_retry_settles_once(side):
    """When the write of the payment and its liquidation fails, the position is as it was before the
    settlement (unpaid, its funding_ts unchanged), so the same settlement can be replayed."""
    store = FailingStore()
    b, pos = opened(side, store)
    before, rate = copy.deepcopy(pos), 0.11 * sgn(side)
    store.fail = "record_funding"
    with pytest.raises(OSError):
        b.settle_funding("BTC", rate, 8.0, 100.0, float(T0 + 3600))
    assert pos == before and b.positions == {"BTC": pos} and b.realized == 0.0
    assert b.recent_positions() == [] and b.day_net(float(T0 + 3600), "UTC") == 0.0
    assert store.funding == [] and store.pieces == {} and store.rows[pos.id] == before
    store.fail = None
    pay, t = b.settle_funding("BTC", rate, 8.0, 100.0, float(T0 + 3600))
    assert pay == pytest.approx(110.0) and t.reason == "liquidation" and t.piece == 1
    assert t.net == pytest.approx(-100.0 - ENTRY_FEE) and b.positions == {} and store.rows == {}
    assert len(store.funding) == 1 and list(store.pieces) == [(pos.id, 1)]
    assert b.settle_funding("BTC", rate, 8.0, 100.0, float(T0 + 3600)) == (0.0, None)
    assert "close_position" not in store.names()


def drained(side: str) -> FakeStore:
    """A store as a broker that saved the payment and its liquidation separately could leave it: the
    funding that used up the margin saved with the position, the liquidation not."""
    store = FakeStore()
    _, pos = opened(side, store)
    pos.margin, pos.funding_paid, pos.funding_ts = -10.0, 110.0, float(T0 + 3600)
    store.update_position(pos)
    return store


@pytest.mark.parametrize("side", SIDES)
def test_a_restarted_book_liquidates_a_position_with_no_margin_on_the_next_price(side):
    store = drained(side)
    again = make_broker(store)
    again.restore()
    assert again.settle_funding("BTC", 0.11 * sgn(side), 8.0, 100.0, float(T0 + 3600)) == (0.0, None)
    [t] = again.check_bar("BTC", quiet_bar(side, T0 + 3600), float(T0 + 3660))
    assert t.reason == "liquidation" and t.exit == 100.0 and t.meta["funding_exhausted"] is True
    assert t.gross == pytest.approx(10.0) and t.funding == pytest.approx(110.0)
    assert t.net == pytest.approx(-100.0 - ENTRY_FEE) and again.positions == {} and store.rows == {}
    marked = make_broker(drained(side))
    marked.restore()
    t = marked.check_liquidation("BTC", at(side, 1.0), float(T0 + 3700))   # no margin left: out at the mark
    assert t.reason == "liquidation" and t.exit == at(side, 1.0) and t.meta["funding_exhausted"] is True
    assert t.net == pytest.approx(-100.0 - ENTRY_FEE) and marked.positions == {}


@pytest.mark.parametrize("side", SIDES)
def test_liquidation_moved_inside_the_stop_by_funding_is_caught_by_the_bar(side):
    b, pos = opened(side, plan=make_plan(side, leverage=40.0, stop=at(side, -1.2)))
    b.settle_funding("BTC", 0.002 * sgn(side), 8.0, 100.0, float(T0 + 30))     # pays 2 of the 25 margin
    assert sgn(side) * (pos.liq_price - pos.stop) > 0                           # liquidation now inside the stop
    worst = sgn(side) * (pos.liq_price - 100.0) - 0.01                         # just through it, short of the stop
    [t] = b.check_bar("BTC", mbar(side, T0, 0.0, 0.2, worst, 0.0), float(T0 + 60))
    assert t.reason == "liquidation" and t.exit == pos.liq_price


# ---------------------------------------------------------------------------------------------- #
# equity, free margin, open risk

@pytest.mark.parametrize("side", SIDES)
def test_equity_marks_open_positions_to_market_and_skips_stale_marks(side):
    b, _ = opened(side)
    b.settle_funding("BTC", 0.0001 * sgn(side), 8.0, 100.0, float(T0 + 600))   # pays 0.10
    now = float(T0 + 1000)
    want = 1000.0 + 10.0 - ENTRY_FEE - 0.1
    assert b.equity({"BTC": (at(side, 1.0), now - 30.0)}, now, 60.0) == pytest.approx(want)
    assert b.equity({"BTC": (at(side, 1.0), now - 60.0)}, now, 60.0) == pytest.approx(want)   # exactly the limit
    assert b.equity({"BTC": (at(side, 1.0), now - 60.5)}, now, 60.0) is None                  # too old
    assert b.equity({}, now, 60.0) is None
    assert b.equity({"BTC": (math.nan, now)}, now, 60.0) is None
    assert b.equity({"BTC": (at(side, 1.0), math.nan)}, now, 60.0) is None
    assert b.equity({"BTC": (at(side, 1.0), now - 1e6)}, now, math.inf) == pytest.approx(want)   # no age limit
    for bad_now, bad_age in ((math.nan, 60.0), (now, -1.0), (now, math.nan), (now, True)):
        with pytest.raises(ValueError):
            b.equity({"BTC": (at(side, 1.0), now)}, bad_now, bad_age)
    t = b.close("BTC", at(side, 1.0), now, "manual")
    assert b.equity({}, now, 60.0) == pytest.approx(1000.0 + t.net)


@pytest.mark.parametrize("side", SIDES)
def test_free_margin_and_open_risk(side):
    b = make_broker()
    other = "short" if side == "long" else "long"
    _, btc = opened(side, broker=b)
    _, eth = opened(other, broker=b, symbol="ETH")
    assert b.free_margin() == pytest.approx(1000.0 - 2 * (100.0 + ENTRY_FEE))
    want_btc, want_eth = risk.open_risk(btc, COSTS), risk.open_risk(eth, COSTS)
    assert want_btc > 0 and want_eth > 0
    assert b.open_risk() == pytest.approx(want_btc + want_eth)
    assert b.open_risk("BTC") == pytest.approx(want_btc) and b.open_risk(symbol="SOL") == 0.0
    assert b.open_risk(side=side) == pytest.approx(want_btc)
    assert b.open_risk("ETH", other) == pytest.approx(want_eth) and b.open_risk("ETH", side) == 0.0
    with pytest.raises(ValueError):
        b.open_risk(side="sideways")
    t = b.close("BTC", at(side, 1.0), float(T0 + 60), "manual")
    assert b.free_margin() == pytest.approx(1000.0 + t.net - 100.0 - ENTRY_FEE)


@pytest.mark.parametrize("side", SIDES)
def test_funding_never_turns_into_free_margin(side):
    """Funding is paid out of the posted margin, so it leaves the account without freeing anything: free
    margin stays the account at the entry price less the margin still posted. Paid funding must not raise
    it (that money is gone) and received funding must not lower it (it sits in the isolated margin)."""
    b, pos = opened(side)
    before = b.free_margin()
    assert before == pytest.approx(1000.0 - 100.0 - ENTRY_FEE)
    pay, _ = b.settle_funding("BTC", 0.001 * sgn(side), 8.0, 100.0, float(T0 + 3600))
    assert pay == pytest.approx(1.0) and pos.margin == pytest.approx(99.0)
    assert b.free_margin() == pytest.approx(before)
    flat = b.equity({"BTC": (100.0, float(T0 + 3600))}, float(T0 + 3600), 60.0)
    assert b.free_margin() == pytest.approx(flat - pos.margin)
    got, _ = b.settle_funding("BTC", -0.002 * sgn(side), 8.0, 100.0, float(T0 + 7200))
    assert got == pytest.approx(-2.0) and pos.margin == pytest.approx(101.0)
    assert b.free_margin() == pytest.approx(before)


@pytest.mark.parametrize("side", SIDES)
def test_free_margin_after_funding_agrees_with_the_cash_through_a_partial_and_a_liquidation(side):
    """Cash view: start, less every fee and funding paid, plus closed results, less margin still posted."""
    b, pos = opened(side)
    b.settle_funding("BTC", 0.001 * sgn(side), 8.0, 100.0, float(T0 + 3600))     # pays 1.00 from the margin
    part = b.close("BTC", 100.0, float(T0 + 3660), "manual", fraction=0.5)      # half out, flat
    cash = 1000.0 - ENTRY_FEE - 1.0 - (part.fees - ENTRY_FEE / 2)                # the half's exit fee
    assert b.free_margin() == pytest.approx(cash - pos.margin)
    assert b.free_margin() == pytest.approx(1000.0 + part.net - pos.margin - pos.fees_paid - pos.funding_paid)
    held = b.free_margin()
    gone = b.check_liquidation("BTC", pos.liq_price, float(T0 + 3720))           # losing the posted margin
    assert gone is not None and gone.reason == "liquidation" and b.positions == {}
    assert b.free_margin() == pytest.approx(held)                               # it was never free
    assert b.free_margin() == pytest.approx(1000.0 + b.realized)


def test_paid_funding_does_not_let_a_bigger_trade_in():
    """The margin check at open uses free margin, so funding paid elsewhere must not make room."""
    b = make_broker(equity=1000.0)
    opened("long", broker=b)                                   # holds 100 margin + 0.50 fee: 899.50 free
    b.settle_funding("BTC", 0.003, 8.0, 100.0, float(T0 + 3600))     # pays 3.00 out of that margin
    tight = make_plan("short", symbol="ETH", qty=89.6)         # margin 896 + fee 4.48 = 900.48 > 899.50
    out = b.open(tight, make_setup("short", symbol="ETH"), float(T0 + 3660))
    assert isinstance(out, Reject) and out.code == "margin"


# ---------------------------------------------------------------------------------------------- #
# day_net

def close_at(b: PerpsPaperBroker, ts: float, px: float) -> float:
    """One whole BTC long opened ten minutes before ts and closed at ts at px: its net."""
    b.open(make_plan("long"), make_setup("long"), ts - 600.0)
    return b.close("BTC", px, ts, "manual").net


def test_day_net_starts_at_local_midnight_on_the_short_spring_day():
    b = make_broker()
    midnight = utc(2026, 3, 8, 8, 0)          # 2026-03-08 00:00 PST
    end = utc(2026, 3, 9, 7, 0)               # 2026-03-09 00:00 PDT: a 23-hour day
    assert end - midnight == 23 * 3600
    before = close_at(b, midnight - 1.0, 99.0)
    first = close_at(b, midnight, 103.0)
    last = close_at(b, end - 1.0, 101.0)
    nxt = close_at(b, end, 102.0)
    assert b.day_net(midnight - 0.5, LA) == pytest.approx(before)
    assert b.day_net(midnight + 3600.0, LA) == pytest.approx(first)
    assert b.day_net(end - 1.0, LA) == pytest.approx(first + last)
    assert b.day_net(end + 60.0, LA) == pytest.approx(nxt)
    assert b.day_net(end - 1.0, "UTC") == pytest.approx(last)   # 06:59:59 UTC: only that piece is today


def test_day_net_covers_the_whole_long_autumn_day():
    b = make_broker()
    midnight = utc(2026, 11, 1, 7, 0)         # 2026-11-01 00:00 PDT
    end = utc(2026, 11, 2, 8, 0)              # 2026-11-02 00:00 PST: a 25-hour day
    assert end - midnight == 25 * 3600
    close_at(b, midnight - 1.0, 99.0)
    first = close_at(b, midnight, 103.0)
    late = close_at(b, end - 1800.0, 101.0)   # 23:30 PST, in the 25th hour
    assert b.day_net(end - 1.0, LA) == pytest.approx(first + late)
    assert b.day_net(end, LA) == 0.0          # a new local day has nothing yet


def test_day_net_refuses_unknown_zones_and_times():
    b = make_broker()
    with pytest.raises(ValueError):
        b.day_net(float(T0), "Mars/Olympus_Mons")
    with pytest.raises(ValueError):
        b.day_net(math.nan, "UTC")


# ---------------------------------------------------------------------------------------------- #
# recent_positions

def test_recent_positions_gives_one_row_per_finished_position_newest_last():
    b = make_broker()
    # BTC long: a partial at 104 on the first minute, the rest closed at 103 ten minutes in
    opened("long", broker=b, partial_px=104.0, partial_pct=0.5)
    [p1] = b.check_bar("BTC", mbar("long", T0, 0.5, 4.5, 0.0, 4.2), float(T0 + 60))
    # ETH short: stopped out at T0 + 240
    opened("short", broker=b, symbol="ETH", ts=float(T0 + 120))
    [e1] = b.check_bar("ETH", mbar("short", T0 + 180, 0.0, 0.5, -2.5, -2.2), float(T0 + 240))
    p2 = b.close("BTC", 103.0, float(T0 + 600), "time")
    # SOL long: only its partial so far, so it is not finished
    opened("long", broker=b, symbol="SOL", ts=float(T0 + 60), partial_px=104.0, partial_pct=0.5)
    b.check_bar("SOL", mbar("long", T0 + 60, 0.5, 4.5, 0.0, 4.2), float(T0 + 120))
    rows = b.recent_positions()
    assert [r.symbol for r in rows] == ["ETH", "BTC"]
    eth_row, btc_row = rows
    assert btc_row.piece == 0 and not btc_row.partial and btc_row.reason == "time"
    assert btc_row.qty == pytest.approx(10.0) and btc_row.margin == pytest.approx(100.0)
    for name in ("gross", "fees", "funding", "net"):
        assert getattr(btc_row, name) == pytest.approx(getattr(p1, name) + getattr(p2, name))
    assert btc_row.r_multiple == pytest.approx(btc_row.net / 20.0)
    assert btc_row.exit == pytest.approx((5.0 * 104.0 + 5.0 * 103.0) / 10.0)
    assert btc_row.opened_at == T0 and btc_row.closed_at == T0 + 600 and btc_row.entry == 100.0
    assert btc_row.meta["pieces"] == 2 and btc_row.meta["r_usd"] == 20.0 and btc_row.meta["cost_usd"] == 1.5
    assert (btc_row.score, btc_row.kind, btc_row.trigger_id) == (72.0, "breakout", "BTC-breakout-1")
    assert btc_row.mfe_r == p2.mfe_r and btc_row.mae_r == p2.mae_r
    assert eth_row.meta["pieces"] == 1 and eth_row.reason == "stop_initial" and eth_row.net == pytest.approx(e1.net)
    assert eth_row.r_multiple == pytest.approx(e1.net / 20.0)
    assert [r.symbol for r in b.recent_positions(1)] == ["BTC"]
    assert b.recent_positions(0) == []
    rows[1].meta["pieces"] = 99                       # the rows are copies
    assert b.recent_positions()[1].meta["pieces"] == 2


def test_recent_positions_keeps_the_newest_thousand():
    b = make_broker(equity=10_000.0)
    for i in range(1005):
        ts = float(T0 + 120 * i)
        b.open(make_plan("long"), make_setup("long"), ts)
        b.close("BTC", 100.0 + (i % 7) * 0.1, ts + 60.0, "time")
    rows = b.recent_positions(5000)
    assert len(rows) == 1000
    assert rows[0].opened_at == T0 + 120 * 5 and rows[-1].opened_at == T0 + 120 * 1004
    assert [r.closed_at for r in rows] == sorted(r.closed_at for r in rows)


# ---------------------------------------------------------------------------------------------- #
# restore and replays

def part_one(b: PerpsPaperBroker, side: str) -> None:
    """Open with a partial target, three quiet minutes, a settlement, then a minute through the target."""
    pos = b.open(make_plan(side), make_setup(side), float(T0), partial_px=at(side, 4.0), partial_pct=0.5,
                 venue="binance")
    assert isinstance(pos, Position)
    for i, (o, best, worst, c) in enumerate([(0.0, 1.0, -0.5, 0.5), (0.5, 2.0, 0.0, 1.5), (1.5, 3.0, 1.0, 2.5)]):
        assert b.check_bar("BTC", mbar(side, T0 + 60 * i, o, best, worst, c), float(T0 + 60 * (i + 1))) == []
    b.settle_funding("BTC", 0.0001, 8.0, at(side, 2.5), float(T0 + 180))
    [p] = b.check_bar("BTC", mbar(side, T0 + 180, 2.5, 4.5, 2.0, 4.0), float(T0 + 240))
    assert p.reason == "partial"


def part_two(b: PerpsPaperBroker, side: str) -> list[ClosedTrade]:
    """A chandelier trail through apply, then the trailed stop is hit."""
    out: list[ClosedTrade] = []
    for i, (o, best, worst, c) in enumerate([(4.0, 5.0, 3.5, 4.8), (4.8, 6.0, 4.5, 5.5), (5.5, 5.6, 3.0, 3.2)]):
        t = T0 + 240 + 60 * i
        out += b.check_bar("BTC", mbar(side, t, o, best, worst, c), float(t + 60))
        pos = b.positions.get("BTC")
        if pos is not None:
            b.apply("BTC", [Action("move_stop", "stop_trail", pos.high_water - sgn(side) * 1.5)], float(t + 60))
    return out


def test_restore_without_a_store_changes_nothing():
    b, pos = opened("long")
    b.restore()
    assert b.positions == {"BTC": pos}


@pytest.mark.parametrize("side", SIDES)
def test_restart_after_a_partial_carries_on_exactly_like_an_uninterrupted_run(side):
    s1, s2 = FakeStore(), FakeStore()
    b1 = make_broker(s1)
    part_one(b1, side)
    part_two(b1, side)
    b2 = make_broker(s2)
    part_one(b2, side)
    b3 = make_broker(s2)
    b3.restore()
    assert b3.positions == b2.positions and b3.realized == b2.realized
    assert b3.free_margin() == b2.free_margin() and b3.recent_positions() == b2.recent_positions() == []
    out = part_two(b3, side)
    assert [t.reason for t in out] == ["stop_trail"] and out[0].piece == 2
    assert s1.calls == s2.calls
    assert b1.positions == b3.positions == {} and b1.realized == b3.realized
    assert b1.recent_positions() == b3.recent_positions() and len(b3.recent_positions()) == 1
    assert b1.day_net(float(T0 + 3600), "UTC") == b3.day_net(float(T0 + 3600), "UTC")


def test_restore_refuses_two_open_positions_on_one_symbol():
    store = FakeStore()
    _, pos = opened("long", store)
    twin = copy.deepcopy(pos)
    twin.id, twin.opened_at = pos.id + "b", pos.opened_at + 1.0
    store.rows[twin.id] = twin
    with pytest.raises(StoreError):
        make_broker(store).restore()


def test_restore_refuses_a_position_row_it_cannot_use():
    store = FakeStore()
    _, pos = opened("long", store)
    store.rows[pos.id].side = "sideways"
    with pytest.raises(StoreError):
        make_broker(store).restore()


def test_restore_reads_only_its_own_book():
    store = FakeStore()
    opened("long", store)
    quick = make_broker(store, variant="quick")
    quick.open(make_plan("short", symbol="ETH"), make_setup("short", symbol="ETH"), float(T0))
    quick.close("ETH", 99.0, float(T0 + 60), "manual")
    again = make_broker(store)
    again.restore()
    assert set(again.positions) == {"BTC"} and again.realized == 0.0 and again.recent_positions() == []


def day_bars(seed: int = 7, n: int = 1440) -> list[Bar]:
    """A seeded random walk of 1m bars from T0, so every run sees the same day."""
    rng = random.Random(seed)
    out: list[Bar] = []
    px = 100.0
    for i in range(n):
        path = [px]
        for _ in range(4):
            path.append(path[-1] + rng.gauss(0.0, 0.12))
        hi = max(path) + abs(rng.gauss(0.0, 0.03))
        lo = min(path) - abs(rng.gauss(0.0, 0.03))
        out.append(Bar(t=T0 + 60 * i, o=path[0], h=hi, l=lo, c=path[-1], v=1.0))
        px = path[-1]
    return out


DAY = day_bars()


def run_day(b: PerpsPaperBroker, bars: list[Bar], side: str, *, replay: bool = False) -> None:
    """Drive one book like the backtester (6.18): funding due at the minute, the entry at the open, the bar
    check, then a chandelier trail through apply. A replay runs only what a restart replays for minutes
    already processed: settlements and bar checks, no entries and no exits (6.21)."""
    s = sgn(side)
    for bar in bars:
        t = float(bar.t)
        if bar.t > T0 and (bar.t - T0) % (8 * 3600) == 0:
            b.settle_funding("BTC", 0.0001 * s, 8.0, bar.o, t)
        if not replay and "BTC" not in b.positions:
            b.open(make_plan(side, fill=bar.o), make_setup(side), t)
        b.check_bar("BTC", bar, t + 60.0)
        pos = b.positions.get("BTC")
        if replay or pos is None:
            continue
        if s * (pos.high_water - pos.entry) >= pos.r_dist:
            b.apply("BTC", [Action("move_stop", "stop_trail", pos.high_water - s * 1.5)], t + 60.0)


@pytest.mark.parametrize("side", SIDES)
def test_replaying_a_day_twice_changes_nothing(side):
    once_store, twice_store = FakeStore(), FakeStore()
    once = make_broker(once_store, equity=10_000.0)
    twice = make_broker(twice_store, equity=10_000.0)
    run_day(once, DAY, side)
    run_day(twice, DAY, side)
    n = len(twice_store.calls)
    run_day(twice, DAY, side, replay=True)
    assert len(twice_store.calls) == n
    assert twice.positions == once.positions and twice.realized == once.realized
    assert twice_store.trades() == once_store.trades() and twice_store.calls == once_store.calls
    assert len(once_store.trades()) >= 5 and once_store.funding             # the day traded and paid funding
    assert any(t.reason == "stop_trail" for t in once_store.trades())       # and the trail did its work


@pytest.mark.parametrize("side", SIDES)
def test_restart_mid_day_replays_to_the_same_book(side):
    whole_store, split_store = FakeStore(), FakeStore()
    whole = make_broker(whole_store, equity=10_000.0)
    run_day(whole, DAY, side)
    first = make_broker(split_store, equity=10_000.0)
    run_day(first, DAY[:700], side)
    second = make_broker(split_store, equity=10_000.0)
    second.restore()
    n = len(split_store.calls)
    run_day(second, DAY[:700], side, replay=True)       # the restart replays the minutes already processed
    assert len(split_store.calls) == n
    run_day(second, DAY[700:], side)
    assert split_store.calls == whole_store.calls
    assert second.positions == whole.positions and second.realized == whole.realized
    assert second.recent_positions(1000) == whole.recent_positions(1000)
    now = float(DAY[-1].t + 60)
    assert second.day_net(now, "UTC") == whole.day_net(now, "UTC")
    assert second.free_margin() == whole.free_margin()


def test_realized_matches_the_store_to_the_last_bit():
    store = FakeStore()
    b = make_broker(store, equity=10_000.0)
    run_day(b, DAY, "long")
    assert b.realized == store.realized("base")


def test_the_broker_never_reads_the_wall_clock():
    def clock() -> float:
        raise AssertionError("the broker read the wall clock")

    store = FakeStore()
    b = make_broker(store, equity=10_000.0, clock=clock)
    run_day(b, DAY[:400], "long")
    again = make_broker(store, equity=10_000.0, clock=clock)
    again.restore()
    run_day(again, DAY[400:500], "long")
    assert again.equity({}, float(T0), 60.0) is not None or again.positions


@pytest.mark.parametrize("side", SIDES)
def test_without_a_store_every_operation_works_the_same(side):
    with_store, without = make_broker(FakeStore()), make_broker(None)
    for b in (with_store, without):
        part_one(b, side)
        part_two(b, side)
    assert with_store.positions == without.positions and with_store.realized == without.realized
    assert with_store.recent_positions() == without.recent_positions()


# ---------------------------------------------------------------------------------------------- #
# a failed write leaves the book as it was

@pytest.mark.parametrize("side", SIDES)
def test_failed_store_write_leaves_the_book_as_it_was(side):
    store = FailingStore()
    b, pos = opened(side, store, partial_px=at(side, 4.0), partial_pct=0.5)
    before = copy.deepcopy(pos)
    store.fail = "update_position"
    with pytest.raises(OSError):
        b.check_bar("BTC", quiet_bar(side), float(T0 + 60))
    assert pos == before
    store.fail = "close_position"
    with pytest.raises(OSError):
        b.check_bar("BTC", mbar(side, T0, 0.5, 4.5, 0.0, 4.2), float(T0 + 60))
    assert pos == before and b.realized == 0.0 and b.positions == {"BTC": pos}
    with pytest.raises(OSError):
        b.close("BTC", at(side, 1.0), float(T0 + 60), "manual")
    with pytest.raises(OSError):
        b.check_liquidation("BTC", pos.liq_price, float(T0 + 60))
    assert pos == before and b.recent_positions() == [] and b.day_net(float(T0 + 60), "UTC") == 0.0
    store.fail = "record_funding"
    with pytest.raises(OSError):
        b.settle_funding("BTC", 0.0001, 8.0, 100.0, float(T0 + 60))
    assert pos == before
    store.fail = None
    # once the disk is back, the same minute takes the partial as piece 1
    [t] = b.check_bar("BTC", mbar(side, T0, 0.5, 4.5, 0.0, 4.2), float(T0 + 60))
    assert t.piece == 1 and t.reason == "partial"


@pytest.mark.parametrize("side", SIDES)
def test_failed_apply_write_keeps_the_old_stop(side):
    store = FailingStore()
    b, pos = opened(side, store)
    b.check_bar("BTC", quiet_bar(side), float(T0 + 60))
    store.fail = "update_position"
    with pytest.raises(OSError):
        b.apply("BTC", [Action("move_stop", "stop_trail", at(side, -1.0)), Action("flag", "trend_flip")],
                float(T0 + 60))
    assert pos.stop == at(side, -2.0) and pos.stop_reason == "stop_initial"
    assert not pos.trail_active and not pos.flipped


def test_failed_open_write_opens_nothing():
    store = FailingStore("open_position")
    b = make_broker(store)
    with pytest.raises(OSError):
        b.open(make_plan("long"), make_setup("long"), float(T0))
    assert b.positions == {} and b.free_margin() == 1000.0


# ---------------------------------------------------------------------------------------------- #
# the real store: PerpsStore on a file under tmp_path

FIRST_ID, SECOND_ID = f"base-BTC-{T0 * 1000}", f"base-BTC-{(T0 + 3720) * 1000}"
FUNDING_RATE = 0.0005


def sqlite_store(path: Path) -> PerpsStore:
    """A PerpsStore on a file; its updated_at stamp is fixed so two runs leave identical rows."""
    store = PerpsStore(path)
    store._clock = lambda: float(T0)
    return store


def read_file(path: Path, sql: str) -> list[tuple]:
    """Rows read straight from the database file through a read-only connection, as an outside reader."""
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def fill_rows(path: Path) -> list[tuple]:
    return read_file(path, "SELECT id, position_id, ts, variant, symbol, side, kind, px, qty, fee, reason "
                           "FROM fills ORDER BY ts, id")


def funding_rows(path: Path) -> list[tuple]:
    return read_file(path, "SELECT ts, variant, position_id, symbol, rate, payment FROM funding ORDER BY ts, rowid")


def real_part_one(b: PerpsPaperBroker, side: str) -> list[ClosedTrade]:
    """Everything before the restart: open with half off at +3, a quiet minute, the partial, an hour's
    funding on the half left, then the stop to breakeven."""
    pos = b.open(make_plan(side), make_setup(side), float(T0), partial_px=at(side, 3.0), partial_pct=0.5,
                 venue="paper")
    assert isinstance(pos, Position) and pos.id == FIRST_ID
    out = b.check_bar("BTC", quiet_bar(side, T0), float(T0 + 60))
    out += b.check_bar("BTC", mbar(side, T0 + 60, 0.5, 3.5, 0.2, 3.2), float(T0 + 120))
    pay, gone = b.settle_funding("BTC", FUNDING_RATE * sgn(side), 8.0, at(side, 3.2), float(T0 + 3600))
    assert pay == pytest.approx(5 * at(side, 3.2) * FUNDING_RATE) and gone is None
    assert b.apply("BTC", [Action("move_stop", "stop_breakeven", 100.0), Action("flag", "stop_breakeven")],
                   float(T0 + 3600)) is True
    return out


def real_replay(b: PerpsPaperBroker, side: str) -> None:
    """What the engine does after a restart: the last processed minute and the last settlement again."""
    assert b.check_bar("BTC", mbar(side, T0 + 60, 0.5, 3.5, 0.2, 3.2), float(T0 + 120)) == []
    assert b.settle_funding("BTC", FUNDING_RATE * sgn(side), 8.0, at(side, 3.2), float(T0 + 3600)) == (0.0, None)


def real_part_two(b: PerpsPaperBroker, side: str) -> list[ClosedTrade]:
    """The minute after the settlement falls through the breakeven stop; then a fresh position opens."""
    out = b.check_bar("BTC", mbar(side, T0 + 3600, 1.0, 1.2, -0.5, -0.3), float(T0 + 3660))
    again = b.open(make_plan(side), make_setup(side), float(T0 + 3720))
    assert isinstance(again, Position) and again.id == SECOND_ID
    out += b.check_bar("BTC", quiet_bar(side, T0 + 3720), float(T0 + 3780))
    return out


def held_in(store: PerpsStore, b: PerpsPaperBroker) -> None:
    """The store holds exactly the book: its open positions, field for field, and the realized sum."""
    assert store.positions("base") == list(b.positions.values())
    assert store.realized("base") == b.realized


@pytest.mark.parametrize("side", SIDES)
def test_real_store_holds_what_the_broker_did_and_a_restart_carries_on_unchanged(side, tmp_path):
    s = sgn(side)
    whole_path, cut_path = tmp_path / "whole.sqlite", tmp_path / "restarted.sqlite"

    with sqlite_store(whole_path) as store:                      # one uninterrupted run
        whole = make_broker(store)
        out_whole = real_part_one(whole, side)
        held_in(store, whole)
        out_whole += real_part_two(whole, side)
        held_in(store, whole)
        whole_trades = store.trades(variant="base")

    with sqlite_store(cut_path) as store:                        # the same run, up to the restart
        first = make_broker(store)
        out_cut = real_part_one(first, side)
        held_in(store, first)
        before = copy.deepcopy(first.positions["BTC"])
        realized, free = first.realized, first.free_margin()
    assert before.qty == pytest.approx(5.0) and before.partial_done and before.breakeven_done
    assert before.stop == 100.0 and before.stop_reason == "stop_breakeven"
    assert before.stops == [[T0, at(side, -2.0), "stop_initial"], [T0 + 3600, 100.0, "stop_breakeven"]]
    assert before.checked_t == T0 + 60 and before.funding_ts == T0 + 3600
    assert before.funding_paid == pytest.approx(5 * at(side, 3.2) * FUNDING_RATE)
    assert before.margin == pytest.approx(50.0 - before.funding_paid)
    assert before.fees_paid == pytest.approx(ENTRY_FEE / 2)
    rows_before = (fill_rows(cut_path), funding_rows(cut_path))

    with sqlite_store(cut_path) as store:                        # a new process on the same file
        second = make_broker(store)
        second.restore()
        assert second.positions == {"BTC": before}
        assert second.realized == realized and second.free_margin() == free
        assert second.recent_positions() == [] and second.positions["BTC"].checked_t == T0 + 60
        real_replay(second, side)
        assert second.positions == {"BTC": before}               # the replay changed nothing
        assert (fill_rows(cut_path), funding_rows(cut_path)) == rows_before
        out_cut += real_part_two(second, side)
        held_in(store, second)
        cut_trades = store.trades(variant="base")

    # the restarted run did exactly what the uninterrupted one did, and the files agree row for row
    assert out_cut == out_whole and cut_trades == whole_trades == out_whole
    assert all(t.meta["notional"] == 1000.0 and t.meta["maker"] is False for t in whole_trades)
    assert second.positions == whole.positions and second.realized == whole.realized
    assert second.recent_positions() == whole.recent_positions()
    assert second.day_net(float(T0 + 3780), "UTC") == whole.day_net(float(T0 + 3780), "UTC")
    assert second.free_margin() == whole.free_margin()
    assert fill_rows(cut_path) == fill_rows(whole_path)
    assert funding_rows(cut_path) == funding_rows(whole_path)
    assert read_file(cut_path, "SELECT id, variant, symbol, data FROM positions") == read_file(
        whole_path, "SELECT id, variant, symbol, data FROM positions")

    # and what is in the file is what the spec's accounting gives
    target, stop_fill = at(side, 3.0), 100.0 - s * max(SLIP * 100.0, OVER * 0.5)
    payment = 5 * at(side, 3.2) * FUNDING_RATE
    part, stopped = out_whole
    assert (part.id, part.piece, part.reason, part.partial) == (FIRST_ID, 1, "partial", True)
    assert part.exit == target and part.qty == pytest.approx(5.0) and part.funding == 0.0
    assert part.gross == pytest.approx(15.0)
    assert part.fees == pytest.approx(ENTRY_FEE / 2 + 5 * target * MAKER)
    assert part.net == pytest.approx(part.gross - part.fees) and part.r_multiple == pytest.approx(part.net / 10.0)
    assert (stopped.id, stopped.piece, stopped.reason, stopped.partial) == (FIRST_ID, 2, "stop_breakeven", False)
    assert stopped.exit == pytest.approx(stop_fill) and stopped.gross == pytest.approx(-0.75)
    assert stopped.fees == pytest.approx(ENTRY_FEE / 2 + 5 * stop_fill * TAKER)
    assert stopped.funding == pytest.approx(payment)            # paid after the partial: all on the second half
    assert stopped.net == pytest.approx(stopped.gross - stopped.fees - payment)
    assert whole.realized == math.fsum([part.net, stopped.net])

    assert fill_rows(whole_path) == [
        (f"{FIRST_ID}:0", FIRST_ID, T0, "base", "BTC", side, "entry", 100.0, 10.0, pytest.approx(ENTRY_FEE),
         "breakout"),
        (f"{FIRST_ID}:1", FIRST_ID, T0 + 120, "base", "BTC", side, "partial", target, pytest.approx(5.0),
         pytest.approx(5 * target * MAKER), "partial"),
        (f"{FIRST_ID}:2", FIRST_ID, T0 + 3660, "base", "BTC", side, "exit", pytest.approx(stop_fill),
         pytest.approx(5.0), pytest.approx(5 * stop_fill * TAKER), "stop_breakeven"),
        (f"{SECOND_ID}:0", SECOND_ID, T0 + 3720, "base", "BTC", side, "entry", 100.0, 10.0,
         pytest.approx(ENTRY_FEE), "breakout"),
    ]
    assert funding_rows(whole_path) == [
        (T0 + 3600, "base", FIRST_ID, "BTC", FUNDING_RATE * s, pytest.approx(payment))]

    [row] = whole.recent_positions()
    assert (row.id, row.piece, row.reason, row.meta["pieces"]) == (FIRST_ID, 0, "stop_breakeven", 2)
    assert row.net == whole.realized and row.funding == pytest.approx(payment)
    left = whole.positions["BTC"]                                # saved above by held_in, row for row
    assert left.id == SECOND_ID and left.checked_t == T0 + 3720 and left.funding_paid == 0.0
    assert whole.free_margin() == pytest.approx(1000.0 + whole.realized - 100.0 - ENTRY_FEE)


def position_rows(path: Path) -> list[tuple]:
    return read_file(path, "SELECT id, variant, symbol, data FROM positions ORDER BY id")


@pytest.mark.parametrize("side", SIDES)
def test_real_store_saves_a_funding_liquidation_whole_or_not_at_all(side, tmp_path):
    """Funding that uses up the margin is saved with its liquidation in one transaction. A failure part-way
    through (here the transaction's last statement, the delete of the position row) saves nothing and puts
    the broker back; the next process replays the settlement once and ends where an uninterrupted run does."""
    rate, when = 0.11 * sgn(side), float(T0 + 3600)
    whole_path, cut_path = tmp_path / "whole.sqlite", tmp_path / "restarted.sqlite"

    with sqlite_store(whole_path) as store:                      # one uninterrupted run
        whole, _ = opened(side, store)
        pay, gone = whole.settle_funding("BTC", rate, 8.0, 100.0, when)
        assert pay == pytest.approx(110.0) and gone.reason == "liquidation" and gone.exit == 100.0
        assert gone.meta["funding_exhausted"] is True and gone.net == pytest.approx(-100.0 - ENTRY_FEE)
        held_in(store, whole)
        assert store.trades(variant="base") == [gone]

    with sqlite_store(cut_path) as store:                        # the same run, but the write fails
        first, pos = opened(side, store)
        before, free = copy.deepcopy(pos), first.free_margin()
        rows_before = (fill_rows(cut_path), funding_rows(cut_path), position_rows(cut_path))
        store._db.execute("CREATE TEMP TRIGGER refuse_delete BEFORE DELETE ON main.positions "
                          "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        with pytest.raises(sqlite3.IntegrityError):
            first.settle_funding("BTC", rate, 8.0, 100.0, when)
        assert first.positions == {"BTC": before} and first.realized == 0.0      # unpaid and still open
        assert first.free_margin() == free and first.recent_positions() == []
        assert (fill_rows(cut_path), funding_rows(cut_path), position_rows(cut_path)) == rows_before
        assert store.trades(variant="base") == []
        held_in(store, first)

    with sqlite_store(cut_path) as store:                        # a new process on the same file
        second = make_broker(store)
        second.restore()
        assert second.positions == {"BTC": before} and second.realized == 0.0
        assert second.settle_funding("BTC", rate, 8.0, 100.0, when) == (pay, gone)     # replayed once
        assert second.settle_funding("BTC", rate, 8.0, 100.0, when) == (0.0, None)
        held_in(store, second)
        assert store.trades(variant="base") == [gone]

    assert second.positions == whole.positions == {} and second.realized == whole.realized
    assert second.recent_positions() == whole.recent_positions()
    assert second.day_net(when, "UTC") == whole.day_net(when, "UTC")
    assert second.free_margin() == whole.free_margin() == pytest.approx(1000.0 - 100.0 - ENTRY_FEE)
    assert fill_rows(cut_path) == fill_rows(whole_path)
    assert [row[6] for row in fill_rows(whole_path)] == ["entry", "liquidation"]
    assert funding_rows(cut_path) == funding_rows(whole_path) == [(when, "base", FIRST_ID, "BTC", rate, pay)]
    assert position_rows(cut_path) == position_rows(whole_path) == []


def test_real_store_keeps_the_extra_meta_of_a_close_across_a_restart(tmp_path):
    path = tmp_path / "perps.sqlite"
    with sqlite_store(path) as store:
        b, _ = opened("long", store)
        t = b.close("BTC", 99.0, float(T0 + 600), "risk_off", meta={"gap_unreplayable": True})
        assert store.trades(variant="base") == [t] and t.meta["gap_unreplayable"] is True
    with sqlite_store(path) as store:
        again = make_broker(store)
        again.restore()
        [row] = again.recent_positions()
        assert row.meta["gap_unreplayable"] is True and row.meta["pieces"] == 1
        assert store.trades(variant="base")[0].meta == t.meta
