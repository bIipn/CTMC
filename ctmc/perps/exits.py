"""Exit management for open perps paper positions (docs/PERPS_SPEC.md 6.9).

The Book calls on_bar_close once per closed 1m bar per open position, after the broker checked that
bar (stop, liquidation, partial) and moved the water marks. The exit manager only reads: the
position, the bar and the exit inputs of the closed bars go in, Actions come out, and the broker
(which owns every position change and saves it) applies them. It keeps no state, reads no clock and
draws no random numbers, so a replay of the same bars gives the same actions.

The rules, in the order of spec 6.9:
  1. event policy (only a real calendar sets minutes_to_event, 6.5): `flatten` closes ("event");
     `protect` proposes the breakeven stop for the event window's slippage (stop slippage x
     event_slip_mult, the fill a stop gets inside the window) with an `event_protect` flag, in a book
     that has a breakeven at all (breakeven_at_r set); `hold` does nothing;
  2. maximum hold: `max_hold_trailing_h` for a proven position (an active trail or a real breakeven),
     else `max_hold_h` ("time");
  3. laggard exit on current R for unproven positions, when `time_stop_h` is set ("time");
  4. breakeven, 5. trail, 6. trend flip: stop candidates.
A close ends the call and comes alone. Otherwise at most one move_stop comes back: the tightest valid
candidate (better for the trade than the current stop and strictly on the losing side of the close),
with its reason; a tie goes to the earlier rule. Flags follow the move, in rule order.

When a flag goes out (the broker turns each into position state):
  * event_protect: with a valid protect proposal, also when a tighter candidate wins the move. While
    the event breakeven stop would sit at or beyond the close, nothing is proposed or flagged, so the
    protection is tried again on the next bar before the release.
  * stop_breakeven: the breakeven conditions hold and, after this call, the stop sits at or beyond
    breakeven_stop(pos): through its own candidate, a tighter winning candidate, or an earlier move
    (an event protect or a flip). Never while the stop is still short of breakeven: the position
    would count as proven (the long hold) while it is still fully at risk.
  * trend_flip: on the flip itself, also when its stop is not tighter than the current one (the
    current stop already protects at least as much). The flip waits while ATR(trail_tf) is unknown,
    so the flag never goes out without its tightening. With flip_tighten_atr unset the rule is off:
    no flag, no tightening, and the trail keeps its own distance (a book that holds through pullbacks).

Unknown is never zero: an ATR, swing, trend or event value that is missing, not a number, not finite,
too large for a float (or not positive, for prices and ATRs; a trend other than -1, 0, +1) is unknown.
A threshold or a distance floor with an unknown input is not met yet (breakeven, the trail, the flip;
a trail floor whose multiplier is 0 needs no input); an alternative with an unknown input is simply
not offered (the swing-based breakeven price). Of the two breakeven prices the better valid one is
used: when the better one sits at or beyond the close, the other still protects the trade. A negative
minutes_to_event (the window already started; the contract says 0 inside one) counts as inside the
window. A bar with an unusable close, or a position without a usable entry, stop or R distance, gets
only the closes that need no price (the event flatten and the maximum hold).
"""
from __future__ import annotations

import math

from ctmc.perps.models import Action, Bar, ExitInputs, Position, sign

_EVENT_POLICIES = ("protect", "flatten", "hold")
_TRAIL_MODES = ("chandelier", "swing")
_TRAIL_TFS = ("5m", "15m", "1h", "4h")
_PROTECT_MIN_R = 0.5      # the event protect needs this much best excursion, in R
_BE_SWING_ATR = 0.1       # the breakeven stop may sit this far under the 15m swing low, in ATR(15m)
_TRAIL_SWING_ATR = 0.25   # the swing trail sits this far under the 15m swing low, in ATR(15m)
_HOUR = 3600.0


def _num(value, positive: bool = False) -> float | None:
    """A finite float, or None when the value is missing, not a number (bools included), infinite,
    NaN, too large for a float, or <= 0 with `positive`. Feed values pass through here: unknown never
    counts as zero, and no value can make the exit manager raise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:                           # an int beyond any float (json.loads makes these)
        return None
    if not math.isfinite(value) or (positive and value <= 0.0):
        return None
    return value


def _direction(value) -> int | None:
    """+1, 0 or -1, or None for anything else (an unknown trend is never a flip)."""
    v = _num(value)
    return int(v) if v in (-1.0, 0.0, 1.0) else None


def _setting(cfg: dict, key: str, *, lo: float | None = 0.0, positive: bool = False,
             allow_none: bool = False) -> float | None:
    """One numeric exit setting, read once at construction. The Book passes validated settings; this
    stops a hand-built dict from failing quietly in the middle of a run."""
    if key not in cfg:
        raise ValueError(f"exit setting {key} is missing")
    raw = cfg[key]
    if raw is None and allow_none:
        return None
    value = _num(raw)
    if value is None or (lo is not None and value < lo) or (positive and value <= 0.0):
        need = "above 0" if positive else f">= {lo:g}" if lo is not None else "finite"
        raise ValueError(f"exit setting {key} must be a number {need}"
                         f"{' or null' if allow_none else ''}, got {raw!r}")
    return value


def _choice(cfg: dict, key: str, allowed: tuple[str, ...]) -> str:
    if key not in cfg:
        raise ValueError(f"exit setting {key} is missing")
    if not isinstance(cfg[key], str) or cfg[key] not in allowed:
        raise ValueError(f"exit setting {key} must be one of {list(allowed)}, got {cfg[key]!r}")
    return cfg[key]


def _switch(cfg: dict, key: str) -> bool:
    if key not in cfg:
        raise ValueError(f"exit setting {key} is missing")
    if not isinstance(cfg[key], bool):
        raise ValueError(f"exit setting {key} must be true or false, got {cfg[key]!r}")
    return cfg[key]


def _cost(costs: dict, key: str, below: float) -> float:
    value = _num(costs.get(key))
    if value is None or not 0.0 <= value < below:
        raise ValueError(f"cost setting {key} must be a number from 0 up to {below:g}, got {costs.get(key)!r}")
    return value


class ExitManager:
    """Proposes stop moves, flags and closes for one book's open positions; never changes them."""

    def __init__(self, exits_cfg: dict, costs: dict):
        if not isinstance(exits_cfg, dict) or not isinstance(costs, dict):
            raise ValueError("the exit manager needs the book's exits section and the costs section as mappings")
        cfg = exits_cfg
        self._breakeven_at_r = _setting(cfg, "breakeven_at_r", positive=True, allow_none=True)
        self._breakeven_min_atr = _setting(cfg, "breakeven_min_atr")
        self._breakeven_needs_swing = _switch(cfg, "breakeven_needs_swing")
        self._be_after_partial = _switch(cfg, "be_after_partial")
        self._trail_mode = _choice(cfg, "trail_mode", _TRAIL_MODES)
        self._trail_after_r = _setting(cfg, "trail_after_r", positive=True)
        self._trail_atr_mult = _setting(cfg, "trail_atr_mult", positive=True)
        self._trail_tf = _choice(cfg, "trail_tf", _TRAIL_TFS)
        self._min_trail_atr = _setting(cfg, "min_trail_atr")
        self._min_trail_r = _setting(cfg, "min_trail_r", positive=True)
        self._flip_tighten_atr = _setting(cfg, "flip_tighten_atr", positive=True, allow_none=True)
        self._max_hold_h = _setting(cfg, "max_hold_h", positive=True, allow_none=True)
        self._max_hold_trailing_h = _setting(cfg, "max_hold_trailing_h", positive=True, allow_none=True)
        self._time_stop_h = _setting(cfg, "time_stop_h", positive=True, allow_none=True)
        self._time_stop_min_r = _setting(cfg, "time_stop_min_r", lo=None)
        self._event_policy = _choice(cfg, "event_policy", _EVENT_POLICIES)
        self._event_exit_min = _setting(cfg, "event_exit_min")
        self._taker = _cost(costs, "taker_fee", 1.0)
        self._stop_slip = _cost(costs, "stop_slippage_bps", 1e4) / 1e4
        mult = _num(costs.get("event_slip_mult"))
        if mult is None or mult < 1.0 or self._stop_slip * mult >= 1.0:
            raise ValueError(f"cost setting event_slip_mult must be a number of at least 1 that keeps the stop "
                             f"slippage under 100%, got {costs.get('event_slip_mult')!r}")
        self._event_mult = mult

    def breakeven_stop(self, pos: Position, *, slip_mult: float = 1.0) -> float:
        """The stop price at which a stop-out nets 0 after the taker fee on entry and exit and the stop
        slippage times `slip_mult` (spec 6.9): 1 for the plain breakeven, event_slip_mult for the event
        protect, whose stop would fill inside the window. It assumes a taker entry, so a maker-filled
        entry nets a little above 0."""
        mult = _num(slip_mult)
        if mult is None or mult < 0.0 or self._stop_slip * mult >= 1.0:
            raise ValueError(f"slip_mult must be a number from 0 that keeps the stop slippage under 100%, "
                             f"got {slip_mult!r}")
        taker, slip = self._taker, self._stop_slip * mult
        if sign(pos.side) > 0:
            return pos.entry * (1.0 + taker) / ((1.0 - taker) * (1.0 - slip))
        return pos.entry * (1.0 - taker) / ((1.0 + taker) * (1.0 + slip))

    def on_bar_close(self, pos: Position, bar: Bar, xin: ExitInputs, now: float) -> list[Action]:
        """The actions for `pos` after the closed 1m `bar`: [close] alone, or at most one move_stop
        followed by flags, or []. `now` is bar.t + 60, live and in a backtest."""
        s = sign(pos.side)                          # an unknown side is a broker bug: ValueError
        xin = xin if xin is not None else ExitInputs()
        price = _num(bar.c, positive=True)
        entry = _num(pos.entry, positive=True)
        r_dist = _num(pos.r_dist, positive=True)
        stop = _num(pos.stop, positive=True)
        best_px = _num(pos.high_water, positive=True)
        cur_r = s * (price - entry) / r_dist if None not in (price, entry, r_dist) else None
        fav_r = s * (best_px - entry) / r_dist if None not in (best_px, entry, r_dist) else None
        proven = bool(pos.trail_active or pos.breakeven_done)
        minutes = _num(xin.minutes_to_event)
        in_event = minutes is not None and minutes <= self._event_exit_min

        reason = self._close_reason(pos, bar, now, in_event, proven, cur_r)
        if reason is not None:
            return [Action("close", reason, price)]
        if None in (price, entry, r_dist, stop):
            return []                               # no usable price to place a stop against

        def valid(px: float | None) -> bool:
            """Better for the trade than the current stop and strictly on the losing side of the close."""
            return px is not None and math.isfinite(px) and s * (px - stop) > 0.0 and s * (price - px) > 0.0

        atr = xin.atr if isinstance(xin.atr, dict) else {}
        atr_15m = _num(atr.get("15m"), positive=True)
        atr_trail = _num(atr.get(self._trail_tf), positive=True)
        swing = _num(xin.swing_low_15m if s > 0 else xin.swing_high_15m, positive=True)
        meta = pos.meta if isinstance(pos.meta, dict) else {}
        be = self.breakeven_stop(pos)
        flipped = bool(pos.flipped) and self._flip_tighten_atr is not None      # the flip rule may be off
        candidates: list[tuple[float, str]] = []    # (stop price, reason), in rule order
        protect = earned = flip = False

        # 1. event protect: the breakeven stop for the window's slippage, before a release on a real
        #    calendar, in a book that has a breakeven (no_be never moves its stop to breakeven)
        if (in_event and self._event_policy == "protect" and self._breakeven_at_r is not None
                and fav_r is not None and fav_r >= _PROTECT_MIN_R
                and not pos.breakeven_done and not meta.get("event_protect")):
            protect_be = self.breakeven_stop(pos, slip_mult=self._event_mult)
            if valid(protect_be):
                candidates.append((protect_be, "stop_breakeven"))
                protect = True

        # 4. breakeven: paid enough in R and in ATR(15m), a confirmed 15m swing beyond entry, the partial taken
        if (not pos.breakeven_done and self._breakeven_at_r is not None and atr_15m is not None
                and fav_r is not None
                and s * (best_px - entry) >= max(self._breakeven_at_r * r_dist, self._breakeven_min_atr * atr_15m)
                and (not self._breakeven_needs_swing or (swing is not None and s * (swing - entry) > 0.0))
                and (not self._be_after_partial or pos.partial_done)):
            earned = True
            prices = [be] if swing is None else [be, swing - s * _BE_SWING_ATR * atr_15m]
            # the better (for the trade) of the two prices; when it sits at or beyond the close, the other
            for cand in sorted(prices, key=lambda px: -s * px):
                if valid(cand):
                    candidates.append((cand, "stop_breakeven"))
                    break

        # 5. trail: from trail_after_r, with ATR(trail_tf) known; an ATR(15m) the distance needs must be known too
        if fav_r is not None and fav_r >= self._trail_after_r and atr_trail is not None:
            cand = None
            if self._trail_mode == "chandelier":
                if self._min_trail_atr == 0.0:      # a zero floor does not depend on ATR(15m)
                    floor_atr = 0.0
                else:
                    floor_atr = None if atr_15m is None else self._min_trail_atr * atr_15m
                if floor_atr is not None:
                    mult = self._flip_tighten_atr if flipped else self._trail_atr_mult
                    cand = best_px - s * max(mult * atr_trail, floor_atr, self._min_trail_r * r_dist)
            elif swing is not None and atr_15m is not None:
                cand = swing - s * _TRAIL_SWING_ATR * atr_15m
            if valid(cand):
                candidates.append((cand, "trend_flip" if flipped else "stop_trail"))

        # 6. trend flip: the 1h trend turned against the position (unknown or flat is not a flip)
        if (self._flip_tighten_atr is not None and _direction(xin.trend_1h) == -s and not pos.flipped
                and atr_trail is not None):
            flip = True
            cand = price - s * max(self._flip_tighten_atr * atr_trail, self._min_trail_r * r_dist)
            if valid(cand):
                candidates.append((cand, "trend_flip"))

        chosen: tuple[float, str] | None = None
        for px, why in candidates:
            if chosen is None or s * (px - chosen[0]) > 0.0:   # strictly tighter: a tie keeps the earlier rule
                chosen = (px, why)
        out = [Action("move_stop", chosen[1], chosen[0])] if chosen else []
        final_stop = chosen[0] if chosen else stop
        if protect:
            out.append(Action("flag", "event_protect"))
        if earned and s * (final_stop - be) >= 0.0:
            out.append(Action("flag", "stop_breakeven"))
        if flip:
            out.append(Action("flag", "trend_flip"))
        return out

    def _close_reason(self, pos: Position, bar: Bar, now: float, in_event: bool, proven: bool,
                      cur_r: float | None) -> str | None:
        """The close reason ("event" or "time") when rules 1-3 close the position, in order, else None.
        Only the laggard exit needs a price; the event flatten and the maximum hold close even on an
        unusable bar."""
        if in_event and self._event_policy == "flatten":
            return "event"
        t = _num(now)
        if t is None:                               # the contract is bar.t + 60; fall back to it
            bar_t = _num(bar.t)
            t = None if bar_t is None else bar_t + 60.0
        opened = _num(pos.opened_at)
        if t is None or opened is None:
            return None
        held = t - opened
        limit_h = self._max_hold_trailing_h if proven else self._max_hold_h
        if limit_h is not None and held >= limit_h * _HOUR:
            return "time"
        if (self._time_stop_h is not None and not proven and cur_r is not None
                and held >= self._time_stop_h * _HOUR and cur_r < self._time_stop_min_r):
            return "time"
        return None
