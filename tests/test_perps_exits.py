"""exits.py: the exit manager turns one closed 1m bar into actions and never changes a position.

Every book's exits are built through config.variant_config, the way the Book builds them. Prices sit
around an entry of 100 with an R distance of 2; every rule is checked long and short with mirrored
prices (`at(side, d)` is d price units in the trade's favour, so at("long", 1) = 101 and
at("short", 1) = 99). ATR(15m) is 1 unless a test says otherwise, so with base exits:

    breakeven needs a best price of at(3) (1.5R) and a confirmed 15m swing beyond entry,
    and moves the stop to the better of breakeven_stop and swing - 0.1 x ATR(15m);
    the chandelier trail (from 1R) sits 3 x ATR(15m) = 3 behind the best price;
    a flip tightens to the close - max(1 x ATR, 0.75R) = the close - 1.5.

breakeven_stop is checked against the paper broker's piece accounting, re-derived here from
docs/PERPS_SPEC.md 6.10 (paper.py is not imported).
"""
from __future__ import annotations

import copy
import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ctmc.perps.config import perps_section_config, variant_config
from ctmc.perps.exits import ExitManager
from ctmc.perps.models import Action, Bar, ExitInputs, Position, sign

PCFG = perps_section_config({})
COSTS = PCFG["costs"]
EVENT = COSTS["event_slip_mult"]  # a stop inside an event window fills with this much more slippage
E, R = 100.0, 2.0                 # entry and R distance of the test positions
T0 = 1767225600                   # 2026-01-01 00:00 UTC
H = 3600
SIDES = ("long", "short")


# --- helpers ---------------------------------------------------------------------------------

def em_for(book: str = "base", pcfg: dict = PCFG) -> ExitManager:
    """A book's exit manager, built the way the Book builds it."""
    vcfg = variant_config(pcfg, book)
    return ExitManager(vcfg["exits"], pcfg["costs"])


def em_with(book: str = "base", **exits) -> ExitManager:
    """A book's exit manager with base exit settings changed in the perps section (validated by config)."""
    return em_for(book, perps_section_config({"exits": exits}))


def at(side: str, d: float) -> float:
    """d price units from the entry in the trade's favour (negative: against it)."""
    return E + sign(side) * d


def make_pos(side: str = "long", *, stop: float | None = None, hw: float | None = None, r_dist: float = R,
             opened_at: float = T0, **kw) -> Position:
    s = sign(side)
    initial = E - s * r_dist
    return Position(id=f"base-BTC-{int(opened_at)}", variant="base", symbol="BTC", side=side,
                    opened_at=opened_at, entry=E, qty=0.5, leverage=10, margin=100.0,
                    stop=initial if stop is None else stop, initial_stop=initial,
                    liq_price=E * (1 - s * 0.09), r_usd=15.0, r_dist=r_dist, high_water=hw, **kw)


def make_xin(side: str = "long", *, atr15=1.0, atr5=0.5, atr1h=2.0, swing=None, trend=None, minutes=None,
             atr: dict | None = None) -> ExitInputs:
    """Exit inputs; `swing` goes in the field the side reads (the swing low for a long)."""
    return ExitInputs(atr={"5m": atr5, "15m": atr15, "1h": atr1h} if atr is None else atr,
                      swing_low_15m=swing if side == "long" else None,
                      swing_high_15m=swing if side == "short" else None,
                      trend_1h=trend, minutes_to_event=minutes,
                      event_kind=None if minutes is None else "CPI")


def make_bar(close: float, t: int) -> Bar:
    return Bar(t=t, o=close, h=close, l=close, c=close, v=10.0)


def run(em: ExitManager, pos: Position, close: float, xin: ExitInputs | None = None, held: float = H):
    """on_bar_close for the 1m bar that closes `held` seconds after the fill (now = bar.t + 60)."""
    t = int(pos.opened_at + held - 60)
    return em.on_bar_close(pos, make_bar(close, t), make_xin(pos.side) if xin is None else xin, t + 60)


def mv(price: float, reason: str) -> Action:
    return Action("move_stop", reason, price)


def flag(reason: str) -> Action:
    return Action("flag", reason)


def close(reason: str, price: float | None) -> Action:
    return Action("close", reason, price)


def same(actions: list[Action], expected: list[Action]) -> None:
    """The same actions in the same order; prices compared to 1e-12 relative."""
    assert [(a.kind, a.reason, a.fraction) for a in actions] == [(e.kind, e.reason, e.fraction) for e in expected]
    for got, want in zip(actions, expected):
        if want.price is None:
            assert got.price is None
        else:
            assert got.price == pytest.approx(want.price, rel=1e-12, abs=0.0)


def breakeven_flagged(actions: list[Action]) -> bool:
    return flag("stop_breakeven") in actions


# --- breakeven_stop ----------------------------------------------------------------------------

def test_breakeven_stop_follows_the_spec_formulas():
    em = em_for()
    taker, slip = COSTS["taker_fee"], COSTS["stop_slippage_bps"] / 1e4
    assert em.breakeven_stop(make_pos("long")) == pytest.approx(E * (1 + taker) / ((1 - taker) * (1 - slip)), rel=1e-15)
    assert em.breakeven_stop(make_pos("short")) == pytest.approx(E * (1 - taker) / ((1 + taker) * (1 + slip)), rel=1e-15)


def broker_stop_out_net(side: str, entry: float, stop: float, qty: float, costs: dict) -> float:
    """Net of a full stop-out, re-derived from the paper broker (spec 6.10): open pays the taker fee on
    the notional; a bar that touches the stop (bar.l == stop for a long) fills at
    stop - s x max(stop_slip x stop, overshoot_frac x max(0, s x (stop - extreme))); the exit pays the
    taker fee on the fill; the piece's net is gross - (fees_paid + exit fee) - funding (none here)."""
    s = sign(side)
    slip = costs["stop_slippage_bps"] / 1e4
    fees_paid = qty * entry * costs["taker_fee"]
    extreme = stop
    fill = stop - s * max(slip * stop, costs["overshoot_frac"] * max(0.0, s * (stop - extreme)))
    gross = qty * s * (fill - entry)
    return gross - (fees_paid + qty * fill * costs["taker_fee"])


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("costs_over", [{}, {"taker_fee": 0.00045, "stop_slippage_bps": 3.0}])
def test_a_stop_out_at_breakeven_stop_nets_zero_after_both_fees_and_stop_slippage(side, costs_over):
    pcfg = perps_section_config({"costs": costs_over})
    em = em_for("base", pcfg)
    pos = make_pos(side)
    be = em.breakeven_stop(pos)
    s = sign(side)
    assert s * (be - E) > 0                                   # beyond entry: it pays the costs
    qty = 0.75
    assert broker_stop_out_net(side, E, be, qty, pcfg["costs"]) == pytest.approx(0.0, abs=1e-12)
    assert broker_stop_out_net(side, E, be - s * 0.01, qty, pcfg["costs"]) < 0   # a cent short of it loses
    assert broker_stop_out_net(side, E, be + s * 0.01, qty, pcfg["costs"]) > 0


# --- never changes anything, the same inputs give the same actions ----------------------------

def scenarios() -> list[tuple]:
    """(name, exit manager, position, close, inputs, held): one for every kind of output."""
    return [
        ("event close", em_for("flat_events"), make_pos(hw=at("long", 4.0)), at("long", 2.5),
         make_xin(minutes=5), H),
        ("time close", em_for(), make_pos("short", meta={"cost_usd": 1.2, "event_protect": False}),
         at("short", 0.5), make_xin("short"), 4 * H),
        ("move and three flags", em_for(), make_pos(hw=at("long", 4.0), meta={"cost_usd": 1.2}), at("long", 2.8),
         make_xin(swing=at("long", 1.0), trend=-1, minutes=10), H),
        ("flag only", em_for(), make_pos("short", stop=at("short", -0.25)), at("short", 1.0),
         make_xin("short", trend=1), H),
        ("nothing", em_for(), make_pos(), at("long", 0.5), make_xin(), H),
    ]


@pytest.mark.parametrize("name, em, pos, price, xin, held", scenarios(), ids=[s[0] for s in scenarios()])
def test_never_changes_the_position_or_its_inputs(name, em, pos, price, xin, held):
    pos_before, xin_before = copy.deepcopy(pos), copy.deepcopy(xin)
    first = run(em, pos, price, xin, held)
    assert pos == pos_before and xin == xin_before
    assert bool(first) == (name != "nothing")
    assert all(isinstance(a, Action) for a in first)
    assert run(em, pos, price, xin, held) == first                # deterministic


# --- 1. event policy ---------------------------------------------------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_flat_events_closes_alone_inside_event_exit_min(side):
    em = em_for("flat_events")
    pos = make_pos(side, hw=at(side, 4.0))                       # would also move to breakeven, trail and flip
    x = make_xin(side, swing=at(side, 1.0), trend=-sign(side), minutes=15)
    same(run(em, pos, at(side, 2.5), x), [close("event", at(side, 2.5))])
    same(run(em, pos, at(side, 2.5), make_xin(side, minutes=0)), [close("event", at(side, 2.5))])   # inside the window
    same(run(em, pos, at(side, 2.5), x, held=4 * H), [close("event", at(side, 2.5))])   # the event comes first


@pytest.mark.parametrize("minutes", [15.5, None])
def test_flat_events_does_nothing_outside_the_window_or_without_a_real_calendar(minutes):
    assert run(em_for("flat_events"), make_pos(), at("long", 0.5), make_xin(minutes=minutes)) == []


def test_negative_minutes_to_event_count_as_inside_the_window():
    """The contract says 0 inside a window; a negative count means the window already started."""
    same(run(em_for("flat_events"), make_pos(), at("long", 0.5), make_xin(minutes=-3)), [close("event", at("long", 0.5))])
    em = em_for()
    pos = make_pos(hw=at("long", 1.0))
    same(run(em, pos, at("long", 0.75), make_xin(minutes=-3)),
         [mv(em.breakeven_stop(pos, slip_mult=EVENT), "stop_breakeven"), flag("event_protect")])


@pytest.mark.parametrize("side", SIDES)
def test_protect_proposes_the_breakeven_stop_with_an_event_protect_flag(side):
    em = em_for()
    pos = make_pos(side, hw=at(side, 1.0))                       # best excursion exactly 0.5R
    acts = run(em, pos, at(side, 0.75), make_xin(side, minutes=10))
    # the stop pays the event window's slippage (stop slippage x event_slip_mult), so it sits a little
    # beyond the plain breakeven stop
    same(acts, [mv(em.breakeven_stop(pos, slip_mult=EVENT), "stop_breakeven"), flag("event_protect")])
    assert not breakeven_flagged(acts)                           # breakeven_done stays False


@pytest.mark.parametrize("side", SIDES)
def test_the_event_protect_stop_nets_zero_at_the_event_windows_slippage(side):
    """A stop hit inside the event window fills with stop slippage x event_slip_mult (spec 6.10): a
    stop-out at the protect stop still nets 0 there, where one at the plain breakeven stop would lose."""
    em = em_for()
    pos = make_pos(side)
    plain, event = em.breakeven_stop(pos), em.breakeven_stop(pos, slip_mult=EVENT)
    assert plain == em.breakeven_stop(pos, slip_mult=1.0)
    assert sign(side) * (event - plain) > 0
    in_window = dict(COSTS, stop_slippage_bps=COSTS["stop_slippage_bps"] * EVENT)
    assert broker_stop_out_net(side, E, event, 0.75, in_window) == pytest.approx(0.0, abs=1e-12)
    assert broker_stop_out_net(side, E, plain, 0.75, in_window) < 0


def test_breakeven_stop_refuses_an_unusable_slippage_multiple():
    em = em_for()
    for bad in (math.nan, math.inf, -1.0, True, "3", None, HUGE, 1e4 / COSTS["stop_slippage_bps"]):
        with pytest.raises(ValueError, match="slip_mult"):
            em.breakeven_stop(make_pos(), slip_mult=bad)


def test_protect_needs_half_an_r_of_best_excursion():
    assert run(em_for(), make_pos(hw=at("long", 0.98)), at("long", 0.75), make_xin(minutes=10)) == []


@pytest.mark.parametrize("state", [dict(breakeven_done=True), dict(meta={"event_protect": True})])
def test_protect_happens_once_and_never_after_a_real_breakeven(state):
    pos = make_pos(hw=at("long", 1.0), **state)
    assert run(em_for(), pos, at("long", 0.75), make_xin(minutes=10)) == []


@pytest.mark.parametrize("side", SIDES)
def test_protect_waits_while_the_price_is_back_under_breakeven(side):
    """The breakeven stop would sit beyond the close: nothing is proposed or flagged, so the protection
    is retried on the next bar while the release is still ahead."""
    pos = make_pos(side, hw=at(side, 1.0))
    assert run(em_for(), pos, at(side, 0.1), make_xin(side, minutes=10)) == []


def test_protect_leaves_a_stop_already_past_breakeven_alone():
    pos = make_pos(hw=at("long", 1.0), stop=at("long", 0.5), stop_reason="trend_flip", flipped=True)
    assert run(em_for(), pos, at("long", 0.75), make_xin(minutes=10)) == []


def test_hold_policy_and_fixed_windows_never_move_a_position():
    pos = make_pos(hw=at("long", 1.0))
    assert run(em_with(event_policy="hold"), pos, at("long", 0.75), make_xin(minutes=10)) == []
    assert run(em_for(), pos, at("long", 0.75), make_xin(minutes=None)) == []   # no real calendar: no event (6.5)


@pytest.mark.parametrize("side", SIDES)
def test_no_be_book_never_moves_to_breakeven_before_a_release(side):
    """no_be differs from base only in breakeven_at_r (null): the event protect is a breakeven stop too,
    so the book skips it and never moves its stop to breakeven."""
    pos = make_pos(side, hw=at(side, 1.0))
    assert run(em_for("no_be"), pos, at(side, 0.75), make_xin(side, minutes=10)) == []
    assert run(em_with(breakeven_at_r=None), pos, at(side, 0.75), make_xin(side, minutes=10)) == []
    same(run(em_for(), pos, at(side, 0.75), make_xin(side, minutes=10))[-1:], [flag("event_protect")])   # base does


@pytest.mark.parametrize("side", SIDES)
def test_an_event_protect_move_does_not_count_as_breakeven(side):
    em = em_for()
    be = em.breakeven_stop(make_pos(side))
    protected = dict(hw=at(side, 3.0), stop=be, stop_reason="stop_breakeven", meta={"event_protect": True})
    # the real breakeven still moves the stop under the swing and flags it
    same(run(em, make_pos(side, **protected), at(side, 2.0), make_xin(side, swing=at(side, 1.0))),
         [mv(at(side, 1.0) - sign(side) * 0.1, "stop_breakeven"), flag("stop_breakeven")])
    # with the swing close to entry the stop is already where breakeven puts it: only the flag
    same(run(em, make_pos(side, **protected), at(side, 2.0), make_xin(side, swing=at(side, 0.2))),
         [flag("stop_breakeven")])


# --- 2. maximum hold -----------------------------------------------------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_base_closes_a_position_still_at_risk_after_4h(side):
    em = em_for()
    assert run(em, make_pos(side), at(side, 0.5), held=4 * H - 60) == []
    same(run(em, make_pos(side), at(side, 0.5), held=4 * H), [close("time", at(side, 0.5))])


@pytest.mark.parametrize("proof", [dict(trail_active=True), dict(breakeven_done=True)])
def test_base_lets_a_proven_position_run_12h(proof):
    em = em_for()
    pos = make_pos(**proof)
    assert run(em, pos, at("long", 0.5), held=4 * H) == []
    assert run(em, pos, at("long", 0.5), held=12 * H - 60) == []
    same(run(em, pos, at("long", 0.5), held=12 * H), [close("time", at("long", 0.5))])


def test_quick_book_closes_proven_positions_after_4h():
    em = em_for("quick")
    pos = make_pos(trail_active=True)
    assert run(em, pos, at("long", 0.5), held=4 * H - 60) == []
    same(run(em, pos, at("long", 0.5), held=4 * H), [close("time", at("long", 0.5))])


def test_ride_book_lets_proven_positions_run_48h():
    em = em_for("ride")
    pos = make_pos(breakeven_done=True)
    assert run(em, pos, at("long", 0.5), held=12 * H) == []
    assert run(em, pos, at("long", 0.5), held=48 * H - 60) == []
    same(run(em, pos, at("long", 0.5), held=48 * H), [close("time", at("long", 0.5))])
    same(run(em, make_pos(), at("long", 0.5), held=4 * H), [close("time", at("long", 0.5))])   # unproven: 4 h


def test_no_hold_limit_when_the_settings_are_none():
    em = em_with(max_hold_h=None, max_hold_trailing_h=None)
    assert run(em, make_pos(), at("long", 0.5), held=1000 * H) == []
    assert run(em, make_pos(trail_active=True), at("long", 0.5), held=1000 * H) == []


@pytest.mark.parametrize("day, wall_hours", [((2026, 3, 8, 1, 30), 5), ((2026, 11, 1, 0, 30), 3)])
def test_max_hold_counts_elapsed_seconds_across_dst(day, wall_hours):
    """Four hours of hold are four hours of seconds even when the Pacific clock jumps (2026 DST days)."""
    la = ZoneInfo("America/Los_Angeles")
    opened = datetime(*day, tzinfo=la).timestamp()
    wall = (datetime.fromtimestamp(opened + 4 * H, la).replace(tzinfo=None)
            - datetime.fromtimestamp(opened, la).replace(tzinfo=None))
    assert wall == timedelta(hours=wall_hours)                    # the local clock really jumped
    pos = make_pos(opened_at=opened)
    assert run(em_for(), pos, at("long", 0.5), held=4 * H - 60) == []
    same(run(em_for(), pos, at("long", 0.5), held=4 * H), [close("time", at("long", 0.5))])


@pytest.mark.parametrize("side", SIDES)
def test_a_close_ends_the_call_and_comes_alone(side):
    em = em_for()
    pos = make_pos(side, hw=at(side, 4.0))
    x = make_xin(side, swing=at(side, 1.0), trend=-sign(side), minutes=10)   # protect, breakeven, trail and flip
    assert len(run(em, pos, at(side, 2.8), x, held=4 * H - 60)) == 4         # one move and three flags
    same(run(em, pos, at(side, 2.8), x, held=4 * H), [close("time", at(side, 2.8))])


def test_a_non_finite_now_falls_back_to_the_bar_close_time():
    pos = make_pos()
    t = T0 + 4 * H - 60
    same(em_for().on_bar_close(pos, make_bar(100.5, t), make_xin(), math.nan), [close("time", 100.5)])
    assert em_for().on_bar_close(pos, make_bar(100.5, t - 60), make_xin(), math.nan) == []


# --- 3. laggard exit -----------------------------------------------------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_laggard_exit_uses_current_r_never_the_best_excursion(side):
    em = em_with(time_stop_h=2)
    pos = make_pos(side, hw=at(side, 6.0))                       # it was +3R, it is +0.25R now
    assert run(em, pos, at(side, 0.5), held=2 * H - 60) == []
    same(run(em, pos, at(side, 0.5), held=2 * H), [close("time", at(side, 0.5))])


def test_laggard_exit_boundaries_proven_positions_and_base():
    em = em_with(time_stop_h=2)
    assert not [a for a in run(em, make_pos(), at("long", 1.0), held=2 * H) if a.kind == "close"]  # exactly 0.5R
    same(run(em, make_pos(), at("long", -0.5), held=2 * H), [close("time", at("long", -0.5))])
    assert run(em, make_pos(trail_active=True), at("long", 0.2), held=2 * H) == []     # proven: no laggard exit
    assert run(em_for(), make_pos(), at("long", 0.2), held=3 * H) == []                # off in base


# --- 4. breakeven --------------------------------------------------------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_breakeven_moves_the_stop_under_the_swing_and_flags_it(side):
    em = em_for()
    pos = make_pos(side, hw=at(side, 3.0))                       # exactly 1.5R; the trail at 100 is looser
    same(run(em, pos, at(side, 2.0), make_xin(side, swing=at(side, 1.0))),
         [mv(at(side, 1.0) - sign(side) * 0.1, "stop_breakeven"), flag("stop_breakeven")])


@pytest.mark.parametrize("side", SIDES)
def test_breakeven_stop_wins_when_the_swing_sits_close_to_entry(side):
    em = em_for()
    pos = make_pos(side, hw=at(side, 3.0))
    same(run(em, pos, at(side, 2.0), make_xin(side, swing=at(side, 0.2))),   # swing - 0.1 ATR is inside the costs
         [mv(em.breakeven_stop(pos), "stop_breakeven"), flag("stop_breakeven")])


@pytest.mark.parametrize("side", SIDES)
def test_breakeven_needs_the_r_and_the_atr_threshold(side):
    em = em_for()
    x = make_xin(side, swing=at(side, 1.0))
    assert not breakeven_flagged(run(em, make_pos(side, hw=at(side, 2.98)), at(side, 2.0), x))    # 1.49R
    x4 = make_xin(side, swing=at(side, 1.0), atr15=4.0)          # 1 x ATR(15m) = 4 is more than 1.5R = 3
    assert not breakeven_flagged(run(em, make_pos(side, hw=at(side, 3.9)), at(side, 2.0), x4))
    same(run(em, make_pos(side, hw=at(side, 4.0)), at(side, 2.0), x4),
         [mv(at(side, 1.0) - sign(side) * 0.4, "stop_breakeven"), flag("stop_breakeven")])


@pytest.mark.parametrize("side", SIDES)
def test_breakeven_needs_a_confirmed_swing_beyond_entry(side):
    em = em_for()
    pos = make_pos(side, hw=at(side, 3.0))
    other = "short" if side == "long" else "long"
    for x in (make_xin(side, swing=None), make_xin(side, swing=at(side, 0.0)), make_xin(side, swing=at(side, -0.5)),
              make_xin(other, swing=at(side, 1.0))):            # a swing in the other side's field does not count
        acts = run(em, pos, at(side, 2.0), x)
        same(acts, [mv(at(side, 0.0), "stop_trail")])             # only the trail moves


def test_without_needs_swing_breakeven_uses_breakeven_stop():
    em = em_with(breakeven_needs_swing=False)
    pos = make_pos(hw=at("long", 3.0))
    same(run(em, pos, at("long", 2.0)), [mv(em.breakeven_stop(pos), "stop_breakeven"), flag("stop_breakeven")])


@pytest.mark.parametrize("side", SIDES)
def test_no_be_book_never_moves_to_breakeven(side):
    pos = make_pos(side, hw=at(side, 3.0))
    same(run(em_for("no_be"), pos, at(side, 2.0), make_xin(side, swing=at(side, 1.0))), [mv(at(side, 0.0), "stop_trail")])


@pytest.mark.parametrize("side", SIDES)
def test_scale_book_moves_to_breakeven_only_after_the_partial(side):
    em = em_for("scale")
    x = make_xin(side, swing=at(side, 1.0))
    waiting = make_pos(side, hw=at(side, 3.0), partial_px=at(side, 2.5), partial_pct=0.5)
    same(run(em, waiting, at(side, 2.0), x), [mv(at(side, 0.0), "stop_trail")])
    filled = make_pos(side, hw=at(side, 3.0), partial_px=at(side, 2.5), partial_pct=0.5, partial_done=True)
    same(run(em, filled, at(side, 2.0), x), [mv(at(side, 1.0) - sign(side) * 0.1, "stop_breakeven"),
                                            flag("stop_breakeven")])


@pytest.mark.parametrize("side", SIDES)
def test_breakeven_flag_comes_even_when_a_tighter_trail_wins(side):
    pos = make_pos(side, hw=at(side, 5.0))                       # trail 102 beats breakeven 100.9
    same(run(em_for(), pos, at(side, 3.0), make_xin(side, swing=at(side, 1.0))),
         [mv(at(side, 2.0), "stop_trail"), flag("stop_breakeven")])


@pytest.mark.parametrize("side", SIDES)
def test_breakeven_falls_back_to_the_other_price_when_the_better_one_is_beyond_the_close(side):
    """The better of the two breakeven prices can sit at or beyond the close; the other one still protects
    the trade, so it is used instead of moving nothing."""
    em = em_for()
    pos = make_pos(side, hw=at(side, 3.0))
    be = em.breakeven_stop(pos)
    # the price closed back under the swing: swing - 0.1 ATR (at 2.4) is beyond the close, breakeven_stop is not
    under = make_xin(side, swing=at(side, 2.5))
    same(run(em, pos, at(side, 2.2), under), [mv(be, "stop_breakeven"), flag("stop_breakeven")])
    same(run(em_with(trail_after_r=2.0), pos, at(side, 2.2), under), [mv(be, "stop_breakeven"), flag("stop_breakeven")])
    # the swing sits close to entry and the close just under breakeven_stop: swing - 0.1 ATR (at 0.1) is
    # used; the stop is still short of breakeven, so the position is not proven yet
    near = make_xin(side, swing=at(side, 0.2))
    same(run(em, pos, at(side, 0.12), near), [mv(at(side, 0.1), "stop_breakeven")])


@pytest.mark.parametrize("side", SIDES)
def test_breakeven_is_not_flagged_while_the_stop_is_short_of_breakeven(side):
    """The price fell back under both breakeven prices, so neither is a valid stop. A flag now would make
    the position proven (a 12-hour hold) while it is still fully at risk."""
    pos = make_pos(side, hw=at(side, 3.0))
    x = make_xin(side, swing=at(side, 2.5))
    same(run(em_for(), pos, at(side, 0.1), x), [mv(at(side, 0.0), "stop_trail")])   # the trail stays short of breakeven
    assert run(em_with(trail_after_r=2.0), pos, at(side, 0.1), x) == []              # nothing valid: retried next bar


@pytest.mark.parametrize("side", SIDES)
def test_breakeven_is_flagged_when_the_stop_already_covers_it(side):
    """A flip already pulled the stop past breakeven; once the trade earns breakeven it is proven."""
    pos = make_pos(side, hw=at(side, 3.0), stop=at(side, 0.5), stop_reason="trend_flip", flipped=True)
    same(run(em_for(), pos, at(side, 1.25), make_xin(side, swing=at(side, 0.3))), [flag("stop_breakeven")])


def test_breakeven_done_skips_the_step():
    pos = make_pos(hw=at("long", 3.0), breakeven_done=True)
    same(run(em_for(), pos, at("long", 2.0), make_xin(swing=at("long", 1.0))), [mv(at("long", 0.0), "stop_trail")])


# --- 5. trail ------------------------------------------------------------------------------------

@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("over, dist", [({}, 3.0),                                          # 3 x ATR(15m)
                                        (dict(trail_atr_mult=0.5, min_trail_atr=2.0), 2.0),  # the ATR(15m) floor
                                        (dict(trail_atr_mult=0.5, min_trail_atr=0.5), 1.5)])  # the 0.75R floor
def test_chandelier_trail_sits_the_largest_floor_behind_the_best_price(side, over, dist):
    pos = make_pos(side, hw=at(side, 5.0), breakeven_done=True)
    same(run(em_with(**over), pos, at(side, 4.5)), [mv(at(side, 5.0 - dist), "stop_trail")])


@pytest.mark.parametrize("side", SIDES)
def test_trail_starts_at_trail_after_r(side):
    em = em_for()
    assert run(em, make_pos(side, hw=at(side, 1.98), breakeven_done=True), at(side, 1.0)) == []
    same(run(em, make_pos(side, hw=at(side, 2.0), breakeven_done=True), at(side, 1.0)), [mv(at(side, -1.0), "stop_trail")])


@pytest.mark.parametrize("side", SIDES)
def test_trail_candidate_that_loosens_or_reaches_the_close_is_dropped(side):
    em = em_for()
    proven = dict(breakeven_done=True)
    # candidate 101: under a stop at 101.5 it would loosen; equal to a stop at 101 it is not better
    assert run(em, make_pos(side, hw=at(side, 4.0), stop=at(side, 1.5), **proven), at(side, 3.0)) == []
    assert run(em, make_pos(side, hw=at(side, 4.0), stop=at(side, 1.0), **proven), at(side, 3.0)) == []
    # candidate 103: at the close, or beyond it
    assert run(em, make_pos(side, hw=at(side, 6.0), **proven), at(side, 3.0)) == []
    assert run(em, make_pos(side, hw=at(side, 6.0), **proven), at(side, 2.5)) == []


def test_trail_uses_the_trail_tf_atr_and_waits_for_an_unknown_atr():
    pos = make_pos(hw=at("long", 9.0), breakeven_done=True)
    em1h = em_with(trail_tf="1h")
    same(run(em1h, pos, at("long", 4.0)), [mv(at("long", 3.0), "stop_trail")])     # 3 x ATR(1h) of 2 = 6
    assert run(em1h, pos, at("long", 4.0), make_xin(atr1h=None)) == []
    assert run(em1h, pos, at("long", 4.0), make_xin(atr15=None)) == []              # the ATR(15m) floor is unknown
    same(run(em_with(trail_tf="1h", min_trail_atr=0), pos, at("long", 4.0), make_xin(atr15=None)),
         [mv(at("long", 3.0), "stop_trail")])                                        # a zero floor needs no ATR(15m)
    same(run(em_with(trail_tf="5m"), pos, at("long", 7.0), make_xin(atr5=0.8)),
         [mv(at("long", 9.0 - 2.4), "stop_trail")])                                  # 3 x ATR(5m) of 0.8


@pytest.mark.parametrize("side", SIDES)
def test_trail_after_a_flip_uses_flip_tighten_atr_and_the_trend_flip_reason(side):
    pos = dict(hw=at(side, 6.0), breakeven_done=True)
    same(run(em_for(), make_pos(side, flipped=True, **pos), at(side, 5.0)),
         [mv(at(side, 4.5), "trend_flip")])                                          # the 1.5 floors still hold
    low_floors = em_with(min_trail_atr=0.5, min_trail_r=0.25)
    same(run(low_floors, make_pos(side, flipped=True, **pos), at(side, 5.5)), [mv(at(side, 5.0), "trend_flip")])
    same(run(low_floors, make_pos(side, **pos), at(side, 5.5)), [mv(at(side, 3.0), "stop_trail")])


@pytest.mark.parametrize("side", SIDES)
def test_each_rule_reads_its_own_atr_when_trail_tf_is_not_15m(side):
    """Spec 6.9: breakeven uses atr_15m; the flip (like the trail) uses atr_trail = xin.atr[trail_tf].
    ATR(1h) = 4 and ATR(15m) = 1 here, so a mix-up changes the answer."""
    em = em_with(trail_tf="1h")
    # breakeven: 1.5R = 3 >= max(3, 1 x ATR(15m)); stop = swing - 0.1 x ATR(15m); the 1h chandelier (12) is loose
    same(run(em, make_pos(side, hw=at(side, 3.0)), at(side, 2.0), make_xin(side, swing=at(side, 1.0), atr1h=4.0)),
         [mv(at(side, 1.0) - sign(side) * 0.1, "stop_breakeven"), flag("stop_breakeven")])
    # flip: the close - max(1 x ATR(1h), 0.75R) = the close - 4
    same(run(em, make_pos(side, hw=at(side, 3.0)), at(side, 3.0), make_xin(side, atr1h=4.0, trend=-sign(side))),
         [mv(at(side, -1.0), "trend_flip"), flag("trend_flip")])


@pytest.mark.parametrize("side", SIDES)
def test_swing_trail_after_a_flip_carries_the_trend_flip_reason(side):
    pos = make_pos(side, hw=at(side, 3.0), breakeven_done=True, flipped=True)
    same(run(em_with(trail_mode="swing"), pos, at(side, 2.0), make_xin(side, swing=at(side, 1.5))),
         [mv(at(side, 1.5) - sign(side) * 0.25, "trend_flip")])


@pytest.mark.parametrize("side", SIDES)
def test_swing_trail_mode(side):
    em = em_with(trail_mode="swing")
    pos = make_pos(side, hw=at(side, 3.0), breakeven_done=True)
    same(run(em, pos, at(side, 2.0), make_xin(side, swing=at(side, 1.5))),
         [mv(at(side, 1.5) - sign(side) * 0.25, "stop_trail")])
    assert run(em, pos, at(side, 2.0), make_xin(side, swing=None)) == []
    assert run(em, pos, at(side, 2.0), make_xin(side, swing=at(side, 1.5), atr15=None)) == []


# --- 6. trend flip -------------------------------------------------------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_trend_flip_flags_and_tightens(side):
    em = em_for()
    same(run(em, make_pos(side), at(side, 1.0), make_xin(side, trend=-sign(side))),
         [mv(at(side, -0.5), "trend_flip"), flag("trend_flip")])                    # 0.75R = 1.5 is the floor
    same(run(em, make_pos(side), at(side, 1.0), make_xin(side, trend=-sign(side), atr15=2.0)),
         [mv(at(side, -1.0), "trend_flip"), flag("trend_flip")])                    # 1 x ATR = 2 is larger


@pytest.mark.parametrize("side", SIDES)
def test_trend_flip_is_flagged_even_when_the_stop_is_already_tighter(side):
    pos = make_pos(side, stop=at(side, -0.25))
    same(run(em_for(), pos, at(side, 1.0), make_xin(side, trend=-sign(side))), [flag("trend_flip")])


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("trend", [None, 0, "agrees"])
def test_an_unknown_flat_or_agreeing_trend_is_not_a_flip(side, trend):
    trend = sign(side) if trend == "agrees" else trend
    assert run(em_for(), make_pos(side), at(side, 1.0), make_xin(side, trend=trend)) == []


def test_a_flip_is_acted_on_once():
    pos = make_pos(flipped=True, stop_reason="trend_flip")
    assert run(em_for(), pos, at("long", 1.0), make_xin(trend=-1)) == []


@pytest.mark.parametrize("side", SIDES)
def test_a_flip_waits_for_an_unknown_atr(side):
    """The flag never goes out without its tightening: with ATR(trail_tf) unknown the flip waits."""
    assert run(em_for(), make_pos(side), at(side, 1.0), make_xin(side, trend=-sign(side), atr15=None)) == []


# --- long holds: a 4h trail, no flip rule, no time limit ----------------------------------------------

LONG_HOLD = dict(trail_tf="4h", trail_atr_mult=10, trail_after_r=0.1, min_trail_atr=0, breakeven_at_r=None,
                 flip_tighten_atr=None, max_hold_h=None, max_hold_trailing_h=None, time_stop_h=None,
                 event_policy="hold")
ATR_4H = {"15m": 1.0, "4h": 0.5}          # 10 x ATR(4h) = 5 behind the best price


@pytest.mark.parametrize("side", SIDES)
def test_the_4h_trail_sits_ten_4h_atrs_behind_the_best_price(side):
    em = em_with(trail_tf="4h", trail_atr_mult=10, trail_after_r=0.1, min_trail_atr=0, breakeven_at_r=None)
    xin = make_xin(side, atr=ATR_4H)
    same(run(em, make_pos(side, hw=at(side, 9.0)), at(side, 8.0), xin), [mv(at(side, 4.0), "stop_trail")])
    # best price 2 away: 5 behind it is looser than the stop the trade opened with, so nothing moves
    assert run(em, make_pos(side, hw=at(side, 2.0)), at(side, 1.0), xin) == []
    assert run(em, make_pos(side, hw=at(side, 9.0)), at(side, 8.0), make_xin(side, atr={"15m": 1.0})) == []


@pytest.mark.parametrize("side", SIDES)
def test_flip_tighten_atr_null_switches_the_trend_flip_rule_off(side):
    em = em_with(flip_tighten_atr=None)
    against = make_xin(side, trend=-sign(side))
    assert run(em, make_pos(side), at(side, 1.0), against) == []                    # no tightening, no flag
    # a position flagged while the rule was still on trails at the normal distance again
    flagged = make_pos(side, hw=at(side, 6.0), breakeven_done=True, flipped=True)
    same(run(em, flagged, at(side, 5.0), against), [mv(at(side, 3.0), "stop_trail")])


@pytest.mark.parametrize("side", SIDES)
def test_long_hold_exits_keep_a_trade_for_months_through_events_and_trend_turns(side):
    em = em_with(**LONG_HOLD)
    xin = make_xin(side, atr=ATR_4H, trend=-sign(side), minutes=0, swing=at(side, 1.0))
    pos = make_pos(side, hw=at(side, 2.0))
    assert run(em, pos, at(side, 1.0), xin, held=90 * 24 * H) == []                 # 90 days in: still open
    assert run(em, pos, at(side, -1.5), xin, held=90 * 24 * H) == []                # losing, slow: no laggard exit
    # only the trail moves the stop, and only up
    same(run(em, make_pos(side, hw=at(side, 30.0)), at(side, 28.0), xin, held=90 * 24 * H),
         [mv(at(side, 25.0), "stop_trail")])


# --- output rules ----------------------------------------------------------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_one_move_stop_the_tightest_valid_candidate_then_the_flags(side):
    em = em_for()
    pos = make_pos(side, hw=at(side, 4.0))
    x = make_xin(side, swing=at(side, 1.0), trend=-sign(side), minutes=10)
    # candidates: protect at breakeven (100.15), breakeven 100.9, trail 101.0, flip 101.3
    same(run(em, pos, at(side, 2.8), x),
         [mv(at(side, 1.3), "trend_flip"), flag("event_protect"), flag("stop_breakeven"), flag("trend_flip")])


def test_a_tie_goes_to_the_earlier_rule():
    pos = make_pos(hw=at("long", 4.0), breakeven_done=True)
    # the trail 104 - 3 = 101 and the flip 102.5 - 1.5 = 101: the trail comes first in spec 6.9
    same(run(em_for(), pos, at("long", 2.5), make_xin(trend=-1)), [mv(101.0, "stop_trail"), flag("trend_flip")])


# --- unknown and untrusted inputs ----------------------------------------------------------------

@pytest.mark.parametrize("bad", [math.nan, math.inf, 0.0, -101.0])
def test_an_unusable_close_moves_nothing_but_time_and_events_still_close(bad):
    pos = make_pos(hw=at("long", 4.0))
    x = make_xin(swing=at("long", 1.0), trend=-1, minutes=10)
    assert run(em_for(), pos, bad, x) == []
    same(run(em_for(), pos, bad, x, held=4 * H), [close("time", None)])
    same(run(em_for("flat_events"), pos, bad, x), [close("event", None)])


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("atr", [{"5m": None, "15m": None, "1h": None}, {}])
def test_unknown_atr_holds_every_atr_rule_but_not_the_others(side, atr):
    em = em_for()
    pos = make_pos(side, hw=at(side, 4.0))
    x = make_xin(side, swing=at(side, 1.0), trend=-sign(side), atr=atr)
    assert run(em, pos, at(side, 2.8), x) == []                  # breakeven, trail and flip wait for the ATR
    x_event = make_xin(side, swing=at(side, 1.0), trend=-sign(side), atr=atr, minutes=10)
    same(run(em, pos, at(side, 2.8), x_event), [mv(em.breakeven_stop(pos, slip_mult=EVENT), "stop_breakeven"),
                                                flag("event_protect")])
    same(run(em, pos, at(side, 2.8), x, held=4 * H), [close("time", at(side, 2.8))])


@pytest.mark.parametrize("bad", [math.nan, math.inf, -1.0, 0.0, True, "1.0"])
def test_unusable_atr_values_count_as_unknown(bad):
    pos = make_pos(hw=at("long", 4.0))
    x = make_xin(swing=at("long", 1.0), trend=-1, atr={"5m": bad, "15m": bad, "1h": bad})
    assert run(em_for(), pos, at("long", 2.8), x) == []


@pytest.mark.parametrize("bad", [math.nan, -math.inf, -101.0, "101", True])
def test_unusable_swing_counts_as_unknown(bad):
    pos = make_pos(hw=at("long", 3.0))
    same(run(em_for(), pos, at("long", 2.0), make_xin(swing=bad)), [mv(at("long", 0.0), "stop_trail")])


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("bad", [2, -2, 0.5, True, False, math.nan, "-1", "1"])
def test_odd_trend_values_are_not_a_flip(side, bad):
    assert run(em_for(), make_pos(side), at(side, 1.0), make_xin(side, trend=bad)) == []


@pytest.mark.parametrize("bad", [math.nan, math.inf, "5", True])
def test_unusable_minutes_to_event_is_no_event(bad):
    assert run(em_for("flat_events"), make_pos(), at("long", 0.5), make_xin(minutes=bad)) == []


@pytest.mark.parametrize("field, bad", [("r_dist", 0.0), ("r_dist", math.nan), ("entry", math.nan),
                                        ("entry", -5.0), ("stop", math.nan)])
def test_a_position_without_usable_prices_only_gets_the_closes(field, bad):
    pos = make_pos(hw=at("long", 4.0))
    setattr(pos, field, bad)
    x = make_xin(swing=at("long", 1.0), trend=-1, minutes=10)
    assert run(em_for(), pos, at("long", 2.8), x) == []
    same(run(em_for(), pos, at("long", 2.8), x, held=4 * H), [close("time", at("long", 2.8))])


def test_an_unusable_best_price_unlocks_nothing_but_the_flip_still_works():
    pos = make_pos(hw=math.nan)
    x = make_xin(swing=at("long", 1.0), trend=-1, minutes=10)
    same(run(em_for(), pos, at("long", 1.0), x), [mv(at("long", -0.5), "trend_flip"), flag("trend_flip")])


HUGE = 10 ** 400          # an int no float can hold: json.loads returns one for a long run of digits


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("field", ["trend_1h", "minutes_to_event", "atr", "swing", "close", "high_water", "now"])
@pytest.mark.parametrize("big", [HUGE, -HUGE])
def test_an_integer_too_large_for_a_float_counts_as_unknown(side, field, big):
    """float() raises OverflowError on such an int. The exit manager must treat it as unknown, exactly
    like None or NaN, and keep managing the position instead of raising (rule 3)."""
    em = em_for()

    def actions(value):
        pos = make_pos(side, hw=value if field == "high_water" else at(side, 4.0))
        x = make_xin(side, swing=value if field == "swing" else at(side, 1.0),
                     trend=value if field == "trend_1h" else -sign(side),
                     minutes=value if field == "minutes_to_event" else 10,
                     atr={"5m": value, "15m": value, "1h": value} if field == "atr" else None)
        t = int(pos.opened_at + H - 60)
        bar = make_bar(value if field == "close" else at(side, 2.8), t)
        return em.on_bar_close(pos, bar, x, value if field == "now" else t + 60)

    unknown = math.nan if field in ("close", "high_water", "now") else None
    assert actions(big) == actions(unknown)


def test_missing_exit_inputs_mean_nothing_is_known():
    em = em_for()
    pos = make_pos(hw=at("long", 4.0))
    t = T0 + H - 60
    assert em.on_bar_close(pos, make_bar(at("long", 2.8), t), None, t + 60) == []
    t = T0 + 4 * H - 60
    same(em.on_bar_close(pos, make_bar(at("long", 2.8), t), None, t + 60), [close("time", at("long", 2.8))])


def test_an_unknown_side_is_a_bug_not_a_guess():
    pos = make_pos()
    pos.side = "flat"
    with pytest.raises(ValueError):
        run(em_for(), pos, 100.5, make_xin())


# --- books and settings ----------------------------------------------------------------------------

def test_every_book_builds_its_exit_manager_from_variant_config():
    for name in PCFG["variants"]:
        assert isinstance(em_for(name), ExitManager)


def test_exit_books_differ_from_base_only_where_they_say():
    base = variant_config(PCFG, "base")["exits"]
    assert (base["event_policy"], base["max_hold_h"], base["max_hold_trailing_h"]) == ("protect", 4, 12)
    expected = {"quick": {"max_hold_trailing_h": 4}, "ride": {"max_hold_trailing_h": 48},
                "no_be": {"breakeven_at_r": None}, "scale": {"partial_at": "level", "be_after_partial": True},
                "flat_events": {"event_policy": "flatten"}, "stop5m": {}}
    for name, changed in expected.items():
        exits = variant_config(PCFG, name)["exits"]
        assert {k: v for k, v in exits.items() if base[k] != v} == changed, name


@pytest.mark.parametrize("name", ["stop5m", "retest", "fixed10"])
def test_books_without_exit_overrides_manage_exactly_like_base(name):
    for _, _, pos, price, xin, held in scenarios()[1:]:          # every scenario that uses base exits
        assert run(em_for(name), pos, price, xin, held) == run(em_for(), pos, price, xin, held)


@pytest.mark.parametrize("key, value", [("event_policy", "panic"), ("trail_mode", "parabolic"), ("trail_tf", "1d"),
                                        ("max_hold_h", "4"), ("breakeven_at_r", math.nan),
                                        ("trail_atr_mult", 0.0), ("breakeven_needs_swing", "yes"),
                                        ("flip_tighten_atr", 0.0), ("flip_tighten_atr", "off")])
def test_the_constructor_rejects_bad_exit_settings(key, value):
    exits = dict(variant_config(PCFG, "base")["exits"], **{key: value})
    with pytest.raises(ValueError, match=key):
        ExitManager(exits, COSTS)


@pytest.mark.parametrize("key", ["max_hold_h", "trail_after_r", "event_exit_min", "time_stop_min_r"])
def test_the_constructor_names_a_setting_too_large_for_a_float(key):
    exits = dict(variant_config(PCFG, "base")["exits"], **{key: HUGE})
    with pytest.raises(ValueError, match=key):
        ExitManager(exits, COSTS)


@pytest.mark.parametrize("key", ["taker_fee", "stop_slippage_bps", "event_slip_mult"])
def test_the_constructor_names_a_cost_too_large_for_a_float(key):
    with pytest.raises(ValueError, match=key):
        ExitManager(variant_config(PCFG, "base")["exits"], dict(COSTS, **{key: HUGE}))


def test_the_constructor_names_a_missing_setting():
    exits = dict(variant_config(PCFG, "base")["exits"])
    del exits["trail_after_r"]
    with pytest.raises(ValueError, match="trail_after_r"):
        ExitManager(exits, COSTS)


@pytest.mark.parametrize("costs", [dict(COSTS, taker_fee=-0.001), dict(COSTS, taker_fee=1.0),
                                   dict(COSTS, stop_slippage_bps=math.nan),
                                   {k: v for k, v in COSTS.items() if k != "taker_fee"},
                                   dict(COSTS, event_slip_mult=0.5), dict(COSTS, event_slip_mult=math.nan),
                                   dict(COSTS, event_slip_mult="3"), dict(COSTS, event_slip_mult=True),
                                   dict(COSTS, event_slip_mult=1e4 / COSTS["stop_slippage_bps"]),
                                   {k: v for k, v in COSTS.items() if k != "event_slip_mult"}])
def test_the_constructor_rejects_unusable_costs(costs):
    with pytest.raises(ValueError):
        ExitManager(variant_config(PCFG, "base")["exits"], costs)


def test_settings_are_read_once_at_construction():
    exits = variant_config(PCFG, "base")["exits"]
    em = ExitManager(exits, COSTS)
    exits["max_hold_h"] = 100                                     # a later change to the dict changes nothing
    same(run(em, make_pos(), at("long", 0.5), held=4 * H), [close("time", at("long", 0.5))])
