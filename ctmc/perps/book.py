"""The shared per-book pipeline (docs/PERPS_SPEC.md 6.11): each book's decisions, fills, exits and
journal, and the shadow run that trades every setup so each filter can be judged on what it removed.

The engine and the backtester drive books only through this module, so a live run and a backtest of the
same bars make the same decisions. Nothing here places, signs or holds a real order: the paper broker
models every fill. Decisions use the timestamps passed in; the injected clock only goes to the broker.

Choices the spec leaves open (each the cautious reading):
  * A skip for a safety blocker (SAFETY_BLOCKERS, price_unknown included) does not use up the trigger id:
    it is journaled like note_skip and the level stays free, since nothing was decided on the setup's
    merits. Every other outcome of consider() uses the id up (an entry queued; a filter, kind, stop, room,
    plan or gate refusal), so one setup id gets one decision per book until it re-arms.
  * The saved row of a used id (kv `trigger_ids:<book>`, {id: {"ts": time used, "outcome": ..., "at":
    outcome time}}) keeps the outcome and when it happened: "queued" while an entry waits, "enter" once it
    filled, else the skip code. A queued entry that ends without a fill (moved, margin, a gate refusal at
    the fill, expired, dropped, a fill that raised) keeps its id used, and its row then names that skip
    code. The `used` skip says what happened: "already queued an entry at this level at 13:50", "already
    traded this level at 13:51", "already skipped this level at 13:50 (score)" (times in pcfg["timezone"]),
    or "already decided this level" for an old row saved as the time alone. A row still "queued" after a
    restart is an entry that never filled (waiting orders are not restored); it stays used. A row stamped
    more than 300 s after now is corrupt: it never counts and is pruned by the next decision, use or rearm
    (so it cannot count later either).
  * A price that is not a positive number at the decision is a `price_unknown` skip (after passes_variant),
    before any stop is widened from it. The decision plan is sized from that price (plan_trade's price=).
  * Room is measured with its sign (`s * (target - price) / |price - stop|`): a fill already past the target
    has negative room and fails, where the absolute value would read it as room.
  * A retest needs setup.level and setup.atr; without the level it enters at market, without the ATR the
    fill fails as `moved` (the retest stop cannot be placed). Live, the retest low is the lowest price seen
    since the order was queued; with a bar, the bar's low counts too.
  * An entry fill re-runs the risk gate with the re-made plan, at the fill time, against the book's other
    waiting entries: a loss or a new position since the decision can still stop it (the gate's own code and
    sentence). A fill the broker refuses (margin) is journaled with the broker's own code and sentence. A
    price stamped before the order was queued never fills it.
  * fill_pending's in_event only touches a queued close: its slippage is entry_slippage_bps x
    event_slip_mult (plus half the spread, not scaled). Entries are never planned for an event window (6.8).
  * cancel_entries (called each minute while the event state's blackout is on) journals every waiting entry
    as a final skip; waiting closes stay. A safety code (`event`, the default) frees each id, as a safety
    skip at the decision would, so the level can trade once the window is over; any other code keeps the
    ids used. close() is the immediate close for end_of_data, risk_off and manual, at the queued close's
    fill rule; it drops a close still waiting, and refuses a ts before the position opened (ValueError,
    nothing changed, a waiting close stays).
  * An entry fill leaves `pending` before the gate and the broker run; if either raises, the entry is
    journaled as skip `shutdown` (its id stays used) and the error goes on to the caller.
  * Used trigger ids are pruned after 48 h, or after trigger_ttl_h when that is longer, so pruning never
    re-arms an id early. An id that is not `symbol:side:kind:level` only re-arms by time.
  * drop_pending journals entries only; a waiting close is dropped quietly (its position stays open and
    saved, and the exit manager asks again on the next bar). Its code must be a SKIP_CODES code.
  * A replayed 1m bar (t at or before the position's checked_t) runs neither the price check nor the
    exits. Exits run only for a bar that ends after the position opened. A bar the broker ignores as
    untrusted (6.10) is ignored here too: no exits, no shadow fill, no post-exit sample.
  * post_exit_mfe_r is followed from on_tick, on_bar_1m and on_late_bar stop-outs, over the 1m bars that
    open at or after the exit and end within post_exit_h of it, and written on the first such bar and on
    every improvement, to the store and to the ClosedTrade returned earlier (so a backtest sees it too).
  * The shadow verdict mirrors the book's own pipeline: passes_variant, the price, the widened stop
    (`stop` when unknown), the room from a widened stop, then plan_trade. features["books"] holds every
    book whose plan_trade gave a plan with its widened stop, whatever its filter said.
  * A waiting shadow lapses 60 s after the decision, like a market entry. When no trade was passed to it,
    the first 1m bar that opens within those 60 s fills it at its open (the backtest's rule); a close the
    base exits asked for likewise fills at the next price passed, else at the next bar's open. An id is
    shadowed again once trigger_ttl_h has passed, even while its first shadow is still open. Without a
    known floor the shadow keeps the setup's stop; a shadow whose stop is not on the losing side of its
    fill is dropped. Every call that finishes shadow outcomes (fill_pending, on_bar_1m, on_late_bar,
    settle_funding) records them at once and returns them; nothing is held back for a later call.
"""
from __future__ import annotations

import copy
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ctmc.perps.config import variant_config
from ctmc.perps.exits import ExitManager
from ctmc.perps.models import (SAFETY_BLOCKERS, SETUP_KINDS, SIDES, SKIP_CODES, STOP_BASES, STOP_REASONS, Action, Bar,
                               ClosedTrade, Decision, ExitInputs, PendingOrder, Plan, Position, Reject, Setup,
                               ShadowOutcome, Snapshot, sign)
from ctmc.perps.paper import PerpsPaperBroker
from ctmc.perps.risk import RiskGate, liquidation_price, plan_trade, widen_stop
from ctmc.perps.signals import passes_variant

if TYPE_CHECKING:
    from ctmc.perps.store import PerpsStore

__all__ = ["Book", "FillResult", "ShadowBook", "decide_all", "link_guides"]

log = logging.getLogger(__name__)

_MARKET_TTL_S = 60.0          # a market entry (and a waiting shadow) lapses after this
_PRUNE_S = 48 * 3600.0        # used trigger ids are forgotten after this, or the TTL when longer
_REARM_ATR = 0.5              # a 15m close this many ATR(15m) back past the level re-arms an id
_RETEST_ATR = 0.25            # a retest stop sits this many ATR(15m) beyond the retest low
_RETEST_KINDS = ("breakout", "donchian")
_TRACK_MAX = 200              # stop-outs followed at once per book for the post-exit excursion
_SHADOW_NAME = "shadow"
_SHADOW_EQUITY = 10_000.0     # per shadow trade, so margin never refuses one
_SHADOW_NOTIONAL = 1_000.0    # leverage 1: margin = notional
_SHADOW_MAX = 500             # shadow trades kept at once (open, and separately waiting for a fill); when that
                              # many are open a new setup is left out, never an open one dropped: dropping the
                              # oldest loses every long runner and leaves a record of quick stop-outs only
_FUTURE_S = 300.0             # a used id stamped further ahead of now than this is corrupt
_CLOSE_NOW = ("end_of_data", "risk_off", "manual")      # the reasons Book.close takes

_OUTCOMES = ("queued", "enter")   # a used id's outcome: an entry waiting, an entry filled, else the skip code
_DECIDED = "already decided this level"
_CANCELLED = "event window opened: entry cancelled"
_MOVED = "price moved away"
_NO_TRADE = "no trade within 60 s"
_PRICE_UNKNOWN = "price unknown: no usable price to plan the entry from"
_NO_SNAPSHOT = "price unknown: no snapshot for this coin at the decision"
_STOP_UNKNOWN = "the stop or its minimum distance is unknown, so no stop can be placed"
_DROPPED = {"shutdown": "the desk stopped before the order filled"}


# --------------------------------------------------------------------------------------------- #
# small helpers

def _num(x) -> float | None:
    """x as a finite float, else None (a bool is not a number here, nor an int too large for a float)."""
    if type(x) is float:                # the common case, decided exactly as below without the checks
        return x if math.isfinite(x) else None
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        v = float(x)
    except OverflowError:
        return None
    return v if math.isfinite(v) else None


def _pos(x) -> float | None:
    v = _num(x)
    return v if v is not None and v > 0 else None


def _spread(x) -> float | None:
    v = _num(x)
    return v if v is not None and 0.0 <= v < 1.0 else None


def _when(now, what: str = "now") -> float:
    v = _num(now)
    if v is None:
        raise ValueError(f"{what} must be a finite timestamp, got {now!r}")
    return v


def _floor1(x: float) -> float:
    """Room rounded down to 0.1 R, so 1.97R never reads as the 2.0R it does not have."""
    return math.floor(x * 10) / 10 if math.isfinite(x) else x


def _stop_of(setup: Setup, basis: str):
    stops = setup.stops if isinstance(setup.stops, Mapping) else {}
    return stops.get(basis)


def _room(side: str, target, ref: float, stop: float) -> float | None:
    """Room in R from ref to the target with this stop, with its sign; None = open sky (passes)."""
    t = _num(target)
    if t is None:
        return None
    dist = abs(ref - stop)
    if not dist > 0:
        return -math.inf
    return sign(side) * (t - ref) / dist


def _room_reason(room: float) -> str:
    if not room > 0:
        return "no room left: the price is already at or past the target"
    return f"only {_floor1(room):.1f}R of room to the target once the stop is widened to the floor"


def _bar_t(bar) -> int | None:
    """The open time of a closed whole-minute bar, else None."""
    if getattr(bar, "closed", None) is not True:
        return None
    t = getattr(bar, "t", None)
    if _num(t) is None or t % 60 != 0:
        return None
    return int(t)


def _bar_hl(bar) -> tuple[float, float] | None:
    """(high, low) of a bar whose prices can be trusted (positive, the high and low around the body)."""
    o, h, l, c = (_pos(getattr(bar, k, None)) for k in ("o", "h", "l", "c"))
    if o is None or h is None or l is None or c is None or l > min(o, c) or h < max(o, c):
        return None
    return h, l


def _parse_id(trigger_id) -> tuple[str, str, float] | None:
    """(symbol, side, level) of an id f"{symbol}:{side}:{kind}:{level}", else None."""
    if not isinstance(trigger_id, str):
        return None
    parts = trigger_id.split(":")
    if len(parts) != 4 or parts[1] not in SIDES:
        return None
    try:
        level = float(parts[3])
    except ValueError:
        return None
    return (parts[0], parts[1], level) if math.isfinite(level) else None


def _partial(exits_cfg: Mapping, setup: Setup, plan: Plan) -> tuple[float | None, float]:
    """The partial target and share a new position gets (spec 6.11 Partials); none without partial_at."""
    at = exits_cfg.get("partial_at")
    if at is None:
        return None, 0.0
    s = sign(plan.side)
    if at == "level":
        target = _pos(setup.target)
        px = target if target is not None else plan.fill + s * float(exits_cfg["partial_fallback_r"]) * plan.r_dist
    else:
        r = _num(at)
        if r is None or r <= 0:
            return None, 0.0
        px = plan.fill + s * r * plan.r_dist
    if not (math.isfinite(px) and px > 0):
        return None, 0.0
    return px, float(exits_cfg.get("partial_pct", 0.0))


def _room_key(room) -> float | None:
    """A room in R for ranking: open sky (+inf) counts, anything that is not a usable number is None."""
    if isinstance(room, bool) or not isinstance(room, (int, float)):
        return None
    try:
        v = float(room)
    except OverflowError:
        return None
    return None if math.isnan(v) else v


def _rank(setup: Setup, basis: str, index: Mapping[str, int]) -> tuple:
    """decide_all's order: score, then room for the book's basis (None = minus infinity), then the index
    in `symbols`, long before short, breakout > pullback > reclaim > donchian; the id breaks exact ties."""
    score = _num(setup.score)
    rooms = setup.room_r if isinstance(setup.room_r, Mapping) else {}
    room = _room_key(rooms.get(basis))
    return (-score if score is not None else math.inf,
            -room if room is not None else math.inf,
            index.get(setup.symbol, len(index)),
            SIDES.index(setup.side) if setup.side in SIDES else len(SIDES),
            SETUP_KINDS.index(setup.kind) if setup.kind in SETUP_KINDS else len(SETUP_KINDS),
            str(setup.symbol), str(setup.trigger_id))


@dataclass
class FillResult:
    """What one fill_pending call did: the final Decisions, the positions opened, the pieces closed."""
    decisions: list[Decision] = field(default_factory=list)
    opened: list[Position] = field(default_factory=list)
    closed: list[ClosedTrade] = field(default_factory=list)


@dataclass
class _Tracker:
    """A stop-out followed after the exit for its post-exit excursion."""
    trade: ClosedTrade
    s: int
    r_dist: float
    until: float
    best: float | None = None


# --------------------------------------------------------------------------------------------- #
# one book

class Book:
    """One book: its settings, paper broker, risk gate and exit manager, the orders waiting for a price
    (at most one per symbol) and the trigger ids it has used. It records every final Decision in its
    store (when one is attached) and returns it; callers never record decisions themselves."""

    def __init__(self, vcfg: dict, pcfg: dict, store: PerpsStore | None = None, clock=time.time):
        self.name: str = vcfg["name"]
        listed = pcfg.get("open_books")
        self.opens: bool = listed is None or self.name in listed     # False: it only finishes the trades it holds
        self._follows: str | None = (pcfg.get("guides") or {}).get(self.name)    # the book this one follows
        self._guide: Book | None = None                              # that book, once link_guides has run
        self._strategy: dict = vcfg["strategy"]
        self._risk: dict = vcfg["risk"]
        self._exits_cfg: dict = vcfg["exits"]
        self._costs: dict = pcfg["costs"]
        self._tz: str = pcfg["timezone"]
        self._mmr: dict = dict(pcfg["maintenance_margin"])
        self._max_lev: dict = dict(pcfg["max_leverage"])
        self._basis: str = self._strategy.get("stop_basis", "15m")
        if self._basis not in STOP_BASES:
            raise ValueError(f"book {self.name}: unknown stop basis {self._basis!r}")
        self._entry_mode = self._strategy.get("entry_mode", "market")
        if self._entry_mode not in ("market", "retest"):
            raise ValueError(f"book {self.name}: unknown entry mode {self._entry_mode!r}")
        self._min_rr = float(self._strategy["min_rr"])
        self._ttl_s = float(self._strategy["trigger_ttl_h"]) * 3600.0
        self._retest_min = int(self._strategy.get("retest_minutes", 30))
        self._reentry_max = int(self._risk.get("reentry_max", 0))
        self._reentry_s = float(self._risk.get("reentry_window_min", 60)) * 60.0
        post_h = _num(pcfg.get("post_exit_h", 4))
        self._post_exit_s = max(0.0, post_h) * 3600.0 if post_h is not None else 0.0
        self.broker: PerpsPaperBroker = PerpsPaperBroker(self.name, self._costs, self._risk["starting_equity"],
                                                         self._mmr, store=store, clock=clock,
                                                         refill_below=self._risk.get("refill_below_usd"),
                                                         refill_usd=self._risk.get("refill_usd", 1000.0))
        self.gate: RiskGate = RiskGate(self._risk, self._tz)     # refuses an unknown time zone
        self._zone = ZoneInfo(self._tz)
        self.exits: ExitManager = ExitManager(self._exits_cfg, self._costs)
        self.pending: dict[str, PendingOrder] = {}
        self._store = store
        self._key = f"trigger_ids:{self.name}"
        self._used: dict[str, tuple[float, str | None, float]] = {}  # id -> (time used, outcome, outcome time)
        self._extreme: dict[str, float] = {}          # retest: the low (long) or high seen since queued
        self._trackers: OrderedDict[tuple[str, int], _Tracker] = OrderedDict()
        if store is not None:
            self.broker.restore()                     # idempotent: the engine may restore again
            self._used = self._load_used()

    # ------------------------------------------------------------------------------- decisions

    def consider(self, setup: Setup, snap: Snapshot, now: float) -> Decision | None:
        """Queue an entry for the setup (returns None: the Decision comes when the order fills or lapses)
        or return the final skip Decision. Every outcome uses up the trigger id except a safety skip
        (nothing was decided on the setup's merits, so the level stays free for when the blocker clears)."""
        when = _when(now)
        if getattr(snap, "symbol", None) != setup.symbol:
            raise ValueError(f"the snapshot is for {getattr(snap, 'symbol', None)!r}, the setup for {setup.symbol!r}")
        if self._prune_used(when):                    # rows this decision sees as corrupt go now, so they
            self._save_used()                         # cannot count once the clock passes their stamp
        if self.used(setup.trigger_id, when):
            return self._decide("skip", setup.symbol, when, "used", self._used_reason(setup.trigger_id), setup)
        refused, plan = self._assess(setup, snap)
        if refused is not None and refused.code in SAFETY_BLOCKERS:
            return self._decide("skip", setup.symbol, when, refused.code, refused.reason, setup)
        if refused is None:
            refused = self.gate.allow(self.broker, setup, plan, when, self._entries())
        if refused is not None:
            self._use(setup.trigger_id, when, refused.code)
            return self._decide("skip", setup.symbol, when, refused.code, refused.reason, setup)
        limit = self._retest_limit(setup, snap)
        ttl = self._retest_min * 60.0 if limit is not None else _MARKET_TTL_S
        self._use(setup.trigger_id, when, "queued")
        self.pending[setup.symbol] = PendingOrder(
            kind="entry", symbol=setup.symbol, variant=self.name, created_at=when, expires_at=when + ttl,
            setup=setup, plan=plan, limit=limit, venue=snap.venue if isinstance(snap.venue, str) else "")
        self._extreme.pop(setup.symbol, None)
        return None

    def reentry(self, snap: Snapshot, now: float, build) -> list[Setup]:
        """This book's own re-entry setups for the snapshot's coin (risk.reentry_max > 0): the last finished
        trade on that side was a loss that ended at its stop within reentry_window_min, fewer than reentry_max
        re-entries in a row led up to it, and `build` (Strategy.reentry) finds the price closing back past its
        entry. Read from the closed trades alone, so a restart changes nothing."""
        if self._reentry_max <= 0 or snap.symbol in self.broker.positions or snap.symbol in self.pending:
            return []
        when = _when(now)
        out = []
        for side in SIDES:
            rows = self.broker.recent_on(snap.symbol, side, when - self._reentry_s)
            if not rows:
                continue
            last = rows[0]
            if last.closed_at > when or last.reason not in STOP_REASONS or last.outcome != "loss":
                continue
            if self._reentries(snap.symbol, side) >= self._reentry_max:
                continue
            setup = build(side, last.entry, last.exit, last.closed_at)
            if setup is not None:
                out.append(setup)
        return out

    def _reentries(self, symbol: str, side: str) -> int:
        """How many of the newest finished trades of this coin and side, in a row, were re-entries."""
        n = 0
        for row in self.broker.recent_on(symbol, side, -math.inf):
            if row.kind != "reentry":
                break
            n += 1
            if n >= self._reentry_max:
                break
        return n

    def note_skip(self, symbol: str, now: float, code: str, reason: str,
                  setup: Setup | None = None) -> Decision:
        """Journal a final skip for something the caller chose not to evaluate; the id stays unused."""
        when = _when(now)
        if code not in SKIP_CODES:
            raise ValueError(f"unknown skip code {code!r}")
        return self._decide("skip", symbol, when, code, str(reason), setup)

    def used(self, trigger_id: str, now: float) -> bool:
        """True while the id is used: until trigger_ttl_h after its use, or until rearm frees it. A use
        stamped more than 300 s after now is a corrupt row (a clock that jumped) and never counts."""
        when = _when(now)
        row = self._used.get(trigger_id) if isinstance(trigger_id, str) else None
        if row is None or row[0] - when > _FUTURE_S:
            return False
        return when - row[0] < self._ttl_s

    def rearm(self, symbol: str, close_15m: float, atr_15m: float | None, now: float) -> None:
        """Free this symbol's used ids whose level a closed 15m bar went back past by half an ATR(15m)
        (long id: close < level - 0.5 x ATR), and prune old and corrupt ids."""
        when = _num(now)
        changed = self._prune_used(when) if when is not None else False
        close, atr = _pos(close_15m), _num(atr_15m)
        if close is not None and atr is not None and atr >= 0:
            for tid in list(self._used):
                parsed = _parse_id(tid)
                if parsed is None or parsed[0] != symbol:
                    continue
                _, side, level = parsed
                back = close < level - _REARM_ATR * atr if side == "long" else close > level + _REARM_ATR * atr
                if back:
                    del self._used[tid]
                    changed = True
        if changed:
            self._save_used()

    # ------------------------------------------------------------------------------- waiting orders

    def fill_pending(self, symbol: str, px: float, ts: float, *, bar: Bar | None = None,
                     spread_frac: float | None = None, in_event: bool = False) -> FillResult:
        """Fill the symbol's waiting order at this price if it can (live: each trade, backtest: the next
        1m open with its bar). An entry at or past its expiry never fills; expire_pending journals it.
        `in_event` (a real release window now) raises a waiting close's slippage; entries ignore it."""
        po = self.pending.get(symbol)
        price, when = _pos(px), _num(ts)
        if po is None or price is None or when is None or when < po.created_at:
            return FillResult()                       # a price from before the order was queued never fills it
        if po.kind == "close":
            return self._fill_close(symbol, price, when, spread_frac, in_event)
        if po.expires_at is not None and po.expires_at <= when:
            return FillResult()
        if po.limit is None:
            return self._fill_market(symbol, po, price, when, spread_frac)
        return self._fill_retest(symbol, po, price, when, bar, spread_frac)

    def expire_pending(self, now: float) -> list[Decision]:
        """Journal the entries whose time ran out as skip `expired`."""
        when = _when(now)
        out = []
        for symbol, po in list(self.pending.items()):
            if po.kind != "entry" or po.expires_at is None or po.expires_at > when:
                continue
            del self.pending[symbol]
            self._extreme.pop(symbol, None)
            reason = _NO_TRADE if po.limit is None else f"no retest within {self._retest_min} min"
            self._settle(po, "expired", when)
            out.append(self._decide("skip", symbol, when, "expired", reason, po.setup))
        return out

    def drop_pending(self, now: float, code: str = "shutdown") -> list[Decision]:
        """Drop every waiting order (a clean shutdown): entries are journaled as skips, closes go quietly."""
        when = _when(now)
        if code not in SKIP_CODES:
            raise ValueError(f"unknown skip code {code!r}")
        reason = _DROPPED.get(code, f"the waiting order was dropped ({code})")
        orders = list(self.pending.items())
        self.pending.clear()
        self._extreme.clear()
        out = []
        for symbol, po in orders:
            if po.kind == "entry":
                self._settle(po, code, when)
                out.append(self._decide("skip", symbol, when, code, reason, po.setup))
        return out

    def cancel_entries(self, now: float, code: str = "event", reason: str = _CANCELLED) -> list[Decision]:
        """Journal every waiting entry as a final skip and drop it, for an event window that opened after
        the decision (the engine and the backtester call this each minute while the event state's
        blackout is on, whatever its source). Waiting closes stay. A safety code (SAFETY_BLOCKERS, `event`
        included) frees each id, like a safety skip at the decision: nothing was decided on the setup's
        merits, so the level can trade once the window is over. Any other code keeps the ids used."""
        when = _when(now)
        if code not in SKIP_CODES:
            raise ValueError(f"unknown skip code {code!r}")
        out = []
        for symbol, po in list(self.pending.items()):
            if po.kind != "entry":
                continue
            del self.pending[symbol]
            self._extreme.pop(symbol, None)
            if code in SAFETY_BLOCKERS:
                self._release(po)
            else:
                self._settle(po, code, when)
            out.append(self._decide("skip", symbol, when, code, str(reason), po.setup))
        return out

    def close(self, symbol: str, px: float, ts: float, reason: str, *, meta: dict | None = None,
              spread_frac: float | None = None) -> list[ClosedTrade]:
        """Close the symbol's whole position now, for end_of_data, risk_off (a gap that cannot be replayed
        passes meta={"gap_unreplayable": True}) or manual: at px moved against the position like a waiting
        close (entry slippage plus half the spread when known, taker fee). A close still waiting for the
        symbol is dropped once this one is booked. No position: [] and nothing is written (a close left
        waiting for the gone position is forgotten). A ts before the position opened raises ValueError and
        changes nothing."""
        if reason not in _CLOSE_NOW:
            raise ValueError(f"close() takes {', '.join(_CLOSE_NOW)}, not {reason!r}: the exits queue the others")
        when = _when(ts, "ts")
        pos = self.broker.positions.get(symbol)
        if pos is None:
            self._drop_close(symbol)
            return []
        if when < pos.opened_at:                      # nothing is booked or dropped: a waiting close stays
            raise ValueError(f"the close time {when} is before the {symbol} position opened ({pos.opened_at})")
        price = _pos(px)
        if price is None:
            raise ValueError(f"the close price must be a positive number, got {px!r}")
        side, r_dist = pos.side, pos.r_dist
        fill = price * (1 - sign(side) * self._close_slip(spread_frac, False))
        trades = [self.broker.close(symbol, fill, when, reason, 1.0, meta=meta)]
        self._drop_close(symbol)
        self._follow(trades, side, r_dist)          # only stop-outs are followed: never these three
        return trades

    # ------------------------------------------------------------------------------- prices

    def on_tick(self, symbol: str, lo: float, hi: float, ts: float, in_event: bool = False) -> list[ClosedTrade]:
        pos = self.broker.positions.get(symbol)
        if pos is None:
            return []
        side, r_dist = pos.side, pos.r_dist
        trades = self.broker.check_tick(symbol, lo, hi, ts, in_event)
        self._follow(trades, side, r_dist)
        return trades

    def on_mark(self, symbol: str, mark: float, ts: float) -> list[ClosedTrade]:
        trade = self.broker.check_liquidation(symbol, mark, ts)
        return [trade] if trade is not None else []

    def on_bar_1m(self, symbol: str, bar: Bar, xin: ExitInputs, in_event: bool = False) -> list[ClosedTrade]:
        """A closed 1m bar: the broker's worst-case check, then the exit manager at now = bar.t + 60 (stop
        moves and flags applied at once, a close queued for the next price), then the stop-outs followed
        for their post-exit excursion. A minute already checked, or a bar the broker cannot trust (6.10),
        changes nothing: its close never feeds the exit manager."""
        t = _bar_t(bar)
        if t is None or _bar_hl(bar) is None:
            return []
        now = t + 60.0
        out: list[ClosedTrade] = []
        pos = self.broker.positions.get(symbol)
        if pos is not None and t > pos.checked_t:
            side, r_dist = pos.side, pos.r_dist
            out = self.broker.check_bar(symbol, bar, now, in_event)
            self._follow(out, side, r_dist)
            pos = self.broker.positions.get(symbol)
            if pos is not None and now > pos.opened_at:
                self._run_exits(symbol, pos, bar, xin, now)
        self._watch(symbol, bar, t)
        return out

    def on_late_bar(self, symbol: str, bar: Bar, ts: float) -> list[ClosedTrade]:
        """A 1m bar that arrived late: checked against the current stop and liquidation price only."""
        pos = self.broker.positions.get(symbol)
        if pos is None:
            return []
        side, r_dist = pos.side, pos.r_dist
        trades = self.broker.check_bar(symbol, bar, ts, late=True)
        self._follow(trades, side, r_dist)
        return trades

    def settle_funding(self, symbol: str, rate: float, interval_h: float, mark: float, ts: float) -> list[ClosedTrade]:
        _payment, trade = self.broker.settle_funding(symbol, rate, interval_h, mark, ts)
        return [trade] if trade is not None else []

    # ------------------------------------------------------------------------------- internals

    def _off_guide(self, setup: Setup) -> Reject | None:
        """A book that follows another (perps.guides) takes a setup only on the side that book holds in the
        coin right now: an open trade, not one still waiting for its fill. None: it follows none, or the
        setup is on that side. A guide that was never linked refuses everything rather than letting this
        book trade as if it followed none."""
        if self._follows is None:
            return None
        if self._guide is None:
            return Reject("guide", f"the {self._follows} book is not running")
        held = self._guide.broker.positions.get(setup.symbol)
        if held is None:
            return Reject("guide", f"the {self._follows} book holds no {setup.symbol} trade")
        if held.side != setup.side:
            return Reject("guide", f"the {self._follows} book is {held.side} {setup.symbol}, not {setup.side}")
        return None

    def _assess(self, setup: Setup, snap: Snapshot) -> tuple[Reject | None, Plan | None]:
        """The book's verdict on a setup at the decision, and the plan it would trade: passes_variant, the
        price, the stop widened to the floor from the price (unknown: `stop`), the room from a widened
        stop, plan_trade sized from that same price. The first failure is the verdict. The plan comes back
        whenever plan_trade gives one, so the shadow run can record it even for a book whose filter refused
        the setup."""
        refused = passes_variant(setup, snap, self._strategy, self._tz) or self._off_guide(setup)
        price = _pos(snap.price)
        if price is None:
            return refused or Reject("price_unknown", _PRICE_UNKNOWN), None
        raw = _stop_of(setup, self._basis)
        stop = widen_stop(setup.side, price, raw, setup.atr, self._basis, self._strategy, self._risk,
                          self._costs, snap.spread_frac)
        if stop is None:
            return refused or Reject("stop", _STOP_UNKNOWN), None
        if refused is None and stop != raw:
            room = _room(setup.side, setup.target, price, stop)
            if room is not None and not room >= self._min_rr:
                refused = Reject("room", _room_reason(room))
        plan = self._plan(setup, snap.spread_frac, stop, price=price)
        if refused is None and isinstance(plan, Reject):
            refused = plan
        return refused, plan if isinstance(plan, Plan) else None

    def _plan(self, setup: Setup, spread_frac, stop: float, *, price: float | None = None,
              maker: bool = False) -> Plan | Reject:
        """plan_trade with this book's settings; never in an event window (6.8)."""
        mmr, lev = _num(self._mmr.get(setup.symbol)), _num(self._max_lev.get(setup.symbol))
        if mmr is None or lev is None:
            return Reject("leverage", f"no maintenance margin or leverage limit is set for {setup.symbol}")
        return plan_trade(setup, self._risk, self._costs, mmr, lev, basis=self._basis, spread_frac=spread_frac,
                          price=price, stop=stop, maker_entry=maker)

    def _entries(self) -> dict[str, PendingOrder]:
        return {symbol: po for symbol, po in self.pending.items() if po.kind == "entry"}

    def _retest_limit(self, setup: Setup, snap: Snapshot) -> float | None:
        """The limit price of a retest entry, or None for a market entry (other kinds, no level, or the
        last price already through the level)."""
        if self._entry_mode != "retest" or setup.kind not in _RETEST_KINDS:
            return None
        level, price = _pos(setup.level), _pos(snap.price)
        if level is None or price is None or sign(setup.side) * (level - price) > 0:
            return None
        return level

    def _fill_market(self, symbol: str, po: PendingOrder, price: float, when: float, spread_frac) -> FillResult:
        setup = po.setup
        stop = widen_stop(setup.side, price, _stop_of(setup, self._basis), setup.atr, self._basis,
                          self._strategy, self._risk, self._costs, spread_frac)
        plan = None if stop is None else self._plan(setup, spread_frac, stop, price=price)
        return self._open(symbol, po, plan, when)

    def _fill_retest(self, symbol: str, po: PendingOrder, price: float, when: float, bar,
                     spread_frac) -> FillResult:
        setup, limit = po.setup, po.limit
        s = sign(setup.side)
        hl = _bar_hl(bar) if bar is not None else None
        if hl is not None:                            # backtest: the bar's low (long) is the retest low
            probe, opened = (hl[1] if s > 0 else hl[0]), _pos(bar.o)
        else:                                         # live (or a bar that cannot be trusted): the price
            probe, opened = price, None
        seen = [x for x in (price, probe, self._extreme.get(symbol)) if x is not None]
        extreme = min(seen) if s > 0 else max(seen)
        if probe is None or not s * (limit - probe) > 0:        # long: only a trade below the limit fills
            self._extreme[symbol] = extreme
            return FillResult()
        fill = opened if opened is not None and s * (limit - opened) > 0 else limit
        atr, raw = _num(setup.atr), _num(_stop_of(setup, self._basis))
        plan = None
        if atr is not None and atr >= 0 and raw is not None:
            low_stop = extreme - s * _RETEST_ATR * atr
            wider = min(raw, low_stop) if s > 0 else max(raw, low_stop)
            stop = widen_stop(setup.side, fill, wider, atr, self._basis, self._strategy, self._risk,
                              self._costs, spread_frac)
            if stop is not None:
                plan = self._plan(setup, spread_frac, stop, price=fill, maker=True)
        return self._open(symbol, po, plan, when)

    def _open(self, symbol: str, po: PendingOrder, plan, when: float) -> FillResult:
        """Open the re-planned entry, or journal why not: `moved`, the risk gate run again at the fill time
        against the book's other waiting entries (a loss or a position since the decision can stop it), or
        the broker's own refusal. An entry that does not open keeps its id used; its row names the code.
        The order leaves `pending` first; if the gate or the broker raises, the entry is journaled as skip
        `shutdown` before the error goes on, so an order is never lost without a Decision."""
        self.pending.pop(symbol, None)
        self._extreme.pop(symbol, None)
        setup = po.setup
        try:
            pos = None
            if not isinstance(plan, Plan):
                refused: Reject | None = Reject("moved", _MOVED)
            else:
                room = _room(setup.side, setup.target, plan.fill, plan.stop)
                if room is not None and not room >= self._min_rr:
                    refused = Reject("moved", _MOVED)
                else:
                    refused = self.gate.allow(self.broker, setup, plan, when, self._entries())
            if refused is None:
                partial_px, partial_pct = _partial(self._exits_cfg, setup, plan)
                pos = self.broker.open(plan, setup, when, partial_px=partial_px, partial_pct=partial_pct,
                                       venue=po.venue)
                if isinstance(pos, Reject):
                    refused, pos = pos, None
        except Exception as exc:
            self._fill_failed(symbol, po, when, exc)
            raise
        if pos is not None:
            self._settle(po, "enter", when)
            return FillResult(decisions=[self._decide("enter", symbol, when, "", "", setup, plan)], opened=[pos])
        self._settle(po, refused.code, when)
        return FillResult(decisions=[self._decide("skip", symbol, when, refused.code, refused.reason, setup)])

    def _fill_failed(self, symbol: str, po: PendingOrder, when: float, exc: Exception) -> None:
        """Journal an entry whose fill raised before it opened as skip `shutdown` (its id stays used)."""
        detail = str(exc)[:200]
        reason = f"the fill raised an error before the order opened ({type(exc).__name__}: {detail})"
        log.error("book %s: the %s entry fill raised %s; journaled as skip shutdown", self.name, symbol,
                  type(exc).__name__)
        self._settle(po, "shutdown", when)
        self._decide("skip", symbol, when, "shutdown", reason, po.setup)

    def _fill_close(self, symbol: str, price: float, when: float, spread_frac, in_event) -> FillResult:
        """A queued close at the price moved against the position, taker fee. A close for a position
        already gone is dropped without a trace."""
        po = self.pending.pop(symbol)
        pos = self.broker.positions.get(symbol)
        if pos is None:
            return FillResult()
        fill = price * (1 - sign(pos.side) * self._close_slip(spread_frac, in_event))
        return FillResult(closed=[self.broker.close(symbol, fill, when, po.reason, po.fraction)])

    def _close_slip(self, spread_frac, in_event) -> float:
        """What a close at market gives up, as a fraction of the price: the entry slippage (times
        event_slip_mult inside a release window) plus half the spread when it is known."""
        bps = self._costs["entry_slippage_bps"] * (self._costs["event_slip_mult"] if in_event else 1.0)
        spread = _spread(spread_frac)
        return bps / 1e4 + (spread / 2 if spread is not None else 0.0)

    def _drop_close(self, symbol: str) -> None:
        """Forget the symbol's waiting close (a waiting entry stays)."""
        po = self.pending.get(symbol)
        if po is not None and po.kind == "close":
            del self.pending[symbol]

    def _run_exits(self, symbol: str, pos: Position, bar: Bar, xin: ExitInputs, now: float) -> None:
        actions = self.exits.on_bar_close(pos, bar, xin, now)
        moves = [a for a in actions if a.kind != "close"]
        if moves:
            self.broker.apply(symbol, moves, now)
        for act in actions:
            if act.kind == "close":
                self._queue_close(symbol, act, now)

    def _queue_close(self, symbol: str, act: Action, now: float) -> None:
        if symbol in self.pending:                    # a close already waits: the first one stands
            return
        fraction = _num(act.fraction)
        self.pending[symbol] = PendingOrder(kind="close", symbol=symbol, variant=self.name, created_at=now,
                                            reason=act.reason,
                                            fraction=fraction if fraction is not None and 0 < fraction <= 1 else 1.0)

    def _decide(self, action: str, symbol: str, when: float, code: str = "", reason: str = "",
                setup: Setup | None = None, plan: Plan | None = None) -> Decision:
        """Build one final Decision, record it when a store is attached, and return it."""
        d = Decision(ts=when, symbol=symbol, variant=self.name, action=action, code=code, reason=reason, plan=plan)
        if setup is not None:
            d.side, d.kind, d.score = setup.side, setup.kind, _num(setup.score)
            d.trigger_id = setup.trigger_id if isinstance(setup.trigger_id, str) else ""
            d.reasons = list(setup.reasons or [])
            d.blockers = dict(setup.blockers or {})
            d.components = dict(setup.components or {})
            d.features = copy.deepcopy(setup.features) if isinstance(setup.features, dict) else {}
        if self._store is not None:
            self._store.record_decision(d)
        return d

    # trigger ids -----------------------------------------------------------------------------

    def _used_reason(self, trigger_id: str) -> str:
        """The `used` skip's sentence: what this book already did at the level, and when (local time)."""
        row = self._used.get(trigger_id)
        if row is None or row[1] is None:
            return _DECIDED                           # an old row saved as the time alone
        try:
            at = datetime.fromtimestamp(row[2], self._zone).strftime("%H:%M")
        except (OverflowError, OSError, ValueError):
            return _DECIDED
        if row[1] == "queued":
            return f"already queued an entry at this level at {at}"
        if row[1] == "enter":
            return f"already traded this level at {at}"
        return f"already skipped this level at {at} ({row[1]})"

    def _use(self, trigger_id, when: float, outcome: str) -> None:
        """Mark the id used at `when` with what happened ("queued", or the skip code) and save it."""
        if not isinstance(trigger_id, str) or not trigger_id:
            return                                    # an id-less setup cannot be told apart: not kept
        self._used[trigger_id] = (when, outcome, when)
        self._prune_used(when)
        self._save_used()

    def _row_of(self, po: PendingOrder) -> tuple[str | None, tuple | None]:
        """The queued entry's trigger id and its row, only while the row is still the one this order wrote
        (never one a later decision replaced)."""
        setup = po.setup
        tid = setup.trigger_id if setup is not None else None
        row = self._used.get(tid) if isinstance(tid, str) else None
        if row is None or row[0] != po.created_at:
            return None, None
        return tid, row

    def _settle(self, po: PendingOrder, outcome: str, when: float) -> None:
        """A queued entry ended: "enter" when it filled, else the skip code. Its id stays used, and its row
        now names that outcome and when it happened."""
        tid, row = self._row_of(po)
        if row is not None:
            self._used[tid] = (row[0], outcome, max(row[0], when))
            self._save_used()

    def _release(self, po: PendingOrder) -> None:
        """Free the queued entry's id (a safety cancel): the level can trade again."""
        tid, row = self._row_of(po)
        if row is not None:
            del self._used[tid]
            self._save_used()

    def _prune_used(self, when: float) -> bool:
        """Forget ids used long ago (48 h, or trigger_ttl_h when longer) and rows stamped more than 300 s
        after now, which only a corrupt row or a clock that jumped back can give."""
        keep = max(_PRUNE_S, self._ttl_s)
        old = [tid for tid, (t, _outcome, _at) in self._used.items() if when - t >= keep or t - when > _FUTURE_S]
        for tid in old:
            del self._used[tid]
        return bool(old)

    def _load_used(self) -> dict[str, tuple[float, str | None, float]]:
        """The saved ids: {id: {"ts": time used, "outcome": ..., "at": outcome time}}, or an old row
        {id: time} whose outcome is unknown. A row that cannot be read is ignored; an outcome that is not
        "queued", "enter" or a skip code is unknown; a missing or unreadable "at" (or one before "ts")
        reads as "ts". A row still "queued" after a restart names an entry that never filled (waiting
        orders are not restored): the level stays used until it re-arms or the TTL runs out."""
        raw = self._store.get(self._key, {})
        if not isinstance(raw, Mapping):
            log.warning("book %s: the saved trigger ids are not a mapping; starting with none", self.name)
            return {}
        out: dict[str, tuple[float, str | None, float]] = {}
        for tid, row in raw.items():
            if not isinstance(tid, str) or not tid:
                continue
            if isinstance(row, Mapping):
                when, outcome, at = _num(row.get("ts")), row.get("outcome"), _num(row.get("at"))
                if not isinstance(outcome, str) or (outcome not in _OUTCOMES and outcome not in SKIP_CODES):
                    outcome = None
            else:
                when, outcome, at = _num(row), None, None
            if when is not None:
                out[tid] = (when, outcome, at if at is not None and at >= when else when)
        return out

    def _save_used(self) -> None:
        if self._store is not None:
            self._store.put(self._key, {tid: {"ts": t, "outcome": outcome, "at": at}
                                        for tid, (t, outcome, at) in self._used.items()})

    # post-exit excursion -----------------------------------------------------------------------

    def _follow(self, trades: list[ClosedTrade], side: str, r_dist: float) -> None:
        """Start following each stop-out among `trades` (the position's side and R distance, read before
        the check closed it)."""
        rd = _pos(r_dist)
        if self._post_exit_s <= 0 or rd is None:
            return
        for trade in trades:
            if trade.reason not in STOP_REASONS:
                continue
            closed_at = _num(trade.closed_at)
            if closed_at is None or _pos(trade.exit) is None:
                continue
            key = (trade.id, trade.piece)
            self._trackers[key] = _Tracker(trade, sign(side), rd, closed_at + self._post_exit_s)
            self._trackers.move_to_end(key)
            while len(self._trackers) > _TRACK_MAX:
                self._trackers.popitem(last=False)

    def _watch(self, symbol: str, bar: Bar, t: int) -> None:
        """Fold one closed 1m bar into every stop-out of this symbol still being followed."""
        if not self._trackers:
            return
        prices = _bar_hl(bar)
        hi, lo = prices if prices is not None else (None, None)
        for key, tr in list(self._trackers.items()):
            trade = tr.trade
            if trade.symbol != symbol:
                continue
            if t + 60 > tr.until:                     # past the window: done
                del self._trackers[key]
                continue
            if t < trade.closed_at:
                continue
            extreme = hi if tr.s > 0 else lo
            if extreme is None:
                continue
            value = max(0.0, tr.s * (extreme - trade.exit)) / tr.r_dist
            if tr.best is None or value > tr.best:
                tr.best = value
                if not isinstance(trade.meta, dict):
                    trade.meta = {}
                trade.meta["post_exit_mfe_r"] = value
                if self._store is not None:
                    self._store.update_trade_meta(trade.id, trade.piece, {"post_exit_mfe_r": value})
            if t + 60 >= tr.until:                    # the last bar of the window
                del self._trackers[key]


def link_guides(books: Sequence[Book], pcfg: dict) -> None:
    """Hand every book that follows another (perps.guides) the book it follows, from the books that run
    together. The engine and the backtester call this once they have built their books. A guide that is
    not among them is an error: its follower could never trade."""
    by_name = {book.name: book for book in books}
    for book in books:
        if book._follows is None:
            continue
        guide = by_name.get(book._follows)
        if guide is None:
            raise ValueError(f"book {book.name} follows {book._follows}, which is not among the books that run "
                             f"({', '.join(sorted(by_name))})")
        book._guide = guide


def decide_all(books: Sequence[Book], setups: Sequence[Setup], snaps: Mapping[str, Snapshot],
               now: float, symbols: Sequence[str], reenter=None) -> list[Decision]:
    """Every book considers the boundary's setups best first, so the best setups take the slots and the
    entries already queued count against the limits; the order never depends on which coin's data
    arrived first. A book left out of perps.open_books (book.opens False) decides nothing: no entry, no
    re-entry, no journal row. A setup without a snapshot is journaled `price_unknown` (its id stays unused).
    `reenter(snap, side, level, stopped_px, stopped_at)` builds a book's own re-entry setups, which are
    ranked with the shared ones; without it no book re-enters."""
    when = _when(now)
    index: dict[str, int] = {}
    for i, symbol in enumerate(symbols):
        index.setdefault(symbol, i)
    out: list[Decision] = []
    for book in books:
        if not book.opens:
            continue
        basis = book._basis
        mine = list(setups)
        if reenter is not None:
            for snap in snaps.values():
                mine += book.reentry(snap, when, lambda *a, _snap=snap: reenter(_snap, *a))
        for setup in sorted(mine, key=lambda st: _rank(st, basis, index)):
            snap = snaps.get(setup.symbol) if isinstance(snaps, Mapping) else None
            if snap is None:
                out.append(book.note_skip(setup.symbol, when, "price_unknown", _NO_SNAPSHOT, setup))
                continue
            d = book.consider(setup, snap, when)
            if d is not None:
                out.append(d)
    return out


# --------------------------------------------------------------------------------------------- #
# the shadow run

@dataclass
class _Shadow:
    setup: Setup
    verdicts: dict[str, str]
    books: dict[str, dict]
    created_at: float
    broker: PerpsPaperBroker | None = None
    close: str | None = None          # the exit reason of a close waiting for the next price
    close_at: float = 0.0             # when that close was asked for


class ShadowBook:
    """Every setup with a stop for the default basis traded on paper, one shadow per trigger id: base
    exits, no gate and no portfolio limits, checked on closed 1m bars only, each through its own store-less
    broker. On close it records a ShadowOutcome with each book's verdict, for the filter attribution."""

    def __init__(self, pcfg: dict, books: Sequence[Book], store: PerpsStore | None = None):
        variants = pcfg.get("variants")
        if isinstance(variants, Mapping) and "base" in variants:
            base = variant_config(pcfg, "base")
        else:
            base = {"name": "base", "risk": pcfg["risk"], "strategy": pcfg["strategy"], "exits": pcfg["exits"]}
        self._strategy: dict = base["strategy"]
        self._risk: dict = base["risk"]
        self._exits_cfg: dict = base["exits"]
        self._costs: dict = pcfg["costs"]
        self._mmr: dict = dict(pcfg["maintenance_margin"])
        self._basis: str = self._strategy.get("stop_basis", "15m")
        if self._basis not in STOP_BASES:
            raise ValueError(f"the shadow run: unknown stop basis {self._basis!r}")
        self._ttl_s = float(self._strategy["trigger_ttl_h"]) * 3600.0
        self._exits = ExitManager(self._exits_cfg, self._costs)
        self._books = list(books)
        self._store = store
        self._pending: OrderedDict[int, _Shadow] = OrderedDict()     # by sequence number: an id shadowed
        self._open: OrderedDict[int, _Shadow] = OrderedDict()        # again after its TTL may still be open
        self._seq = 0
        self._seen: dict[str, float] = {}
        self.left_out = 0             # setups not shadowed because _SHADOW_MAX shadows were open

    def consider(self, setup: Setup, snap: Snapshot, now: float) -> None:
        """Queue a shadow trade for the setup (filled at the next price) with every book's verdict. A
        snapshot for another coin (or none) is a caller bug, as in Book.consider: the verdicts need it."""
        when = _when(now)
        if getattr(snap, "symbol", None) != setup.symbol:
            raise ValueError(f"the snapshot is for {getattr(snap, 'symbol', None)!r}, the setup for {setup.symbol!r}")
        if _pos(_stop_of(setup, self._basis)) is None:
            return
        self._expire(when)
        tid = setup.trigger_id if isinstance(setup.trigger_id, str) else ""
        seen = self._seen.get(tid) if tid else None
        if seen is not None and when - seen < self._ttl_s:
            return
        verdicts: dict[str, str] = {}
        books: dict[str, dict] = {}
        for book in self._books:
            refused, plan = book._assess(setup, snap)
            verdicts[book.name] = refused.code if refused is not None else ""
            if plan is not None:
                books[book.name] = {"cost_r": plan.cost_r, "leverage": plan.leverage, "cap": plan.cap,
                                    "stop_pct": abs(plan.fill - plan.stop) / plan.fill}
        if tid:
            self._seen[tid] = when
        while len(self._pending) >= _SHADOW_MAX:
            _, old = self._pending.popitem(last=False)
            log.warning("shadow run: too many shadow trades waiting; dropped %s", old.setup.trigger_id)
        self._seq += 1
        self._pending[self._seq] = _Shadow(setup, verdicts, books, when)

    def fill_pending(self, symbol: str, px: float, ts: float, bar: Bar | None = None,
                     spread_frac: float | None = None, *, in_event: bool = False) -> list[ShadowOutcome]:
        """Fill this coin's waiting shadow closes and entries at the next price; returns the outcomes those
        closes finished (already recorded). A price or time that cannot be used fills nothing. `in_event`
        raises a waiting close's slippage like Book.fill_pending's; shadow entries ignore it."""
        price, when = _pos(px), _num(ts)
        if price is None or when is None:
            return []
        return self._fill(symbol, price, when, spread_frac, in_event)

    def on_bar_1m(self, symbol: str, bar: Bar, xin: ExitInputs, in_event: bool = False) -> list[ShadowOutcome]:
        """A closed 1m bar for every open shadow of this coin: a waiting fill at its open, the broker's
        check, then the base exits. Returns the outcomes this call finished. A bar the broker cannot trust
        (6.10) fills nothing and runs no exits."""
        t = _bar_t(bar)
        if t is None or _bar_hl(bar) is None:
            return []
        now = t + 60.0
        out = self._fill(symbol, float(bar.o), float(t), None, in_event)     # no trade passed since: the open
        for key, sh in list(self._open.items()):
            if sh.setup.symbol != symbol:
                continue
            pos = sh.broker.positions.get(symbol)
            if pos is not None:
                if t <= pos.checked_t:
                    continue
                sh.broker.check_bar(symbol, bar, now, in_event)
                pos = sh.broker.positions.get(symbol)
            if pos is None:
                done = self._finish(key, sh)
                if done is not None:
                    out.append(done)
                continue
            if now > pos.opened_at:
                actions = self._exits.on_bar_close(pos, bar, xin, now)
                moves = [a for a in actions if a.kind != "close"]
                if moves:
                    sh.broker.apply(symbol, moves, now)
                closes = [a for a in actions if a.kind == "close"]
                if closes and sh.close is None:
                    sh.close, sh.close_at = closes[0].reason, now
        return out

    def on_late_bar(self, symbol: str, bar: Bar, ts: float) -> list[ShadowOutcome]:
        """A late 1m bar against every open shadow of this coin; returns the outcomes it finished."""
        out: list[ShadowOutcome] = []
        for key, sh in list(self._open.items()):
            if sh.setup.symbol != symbol:
                continue
            if symbol in sh.broker.positions:
                sh.broker.check_bar(symbol, bar, ts, late=True)
            if symbol not in sh.broker.positions:
                done = self._finish(key, sh)
                if done is not None:
                    out.append(done)
        return out

    def settle_funding(self, symbol: str, rate: float, interval_h: float, mark: float,
                       ts: float) -> list[ShadowOutcome]:
        """Funding for every open shadow of this coin; returns the outcomes it finished (a liquidation)."""
        out: list[ShadowOutcome] = []
        for key, sh in list(self._open.items()):
            if sh.setup.symbol != symbol:
                continue
            if symbol in sh.broker.positions:
                sh.broker.settle_funding(symbol, rate, interval_h, mark, ts)
            if symbol not in sh.broker.positions:
                done = self._finish(key, sh)
                if done is not None:
                    out.append(done)
        return out

    # ------------------------------------------------------------------------------- internals

    def _fill(self, symbol: str, price: float, when: float, spread_frac,
              in_event: bool = False) -> list[ShadowOutcome]:
        """Fill this coin's waiting shadow closes (asked for at or before `when`; in_event raises their
        slippage) and entries (decided at or before `when`, within 60 s) at this price; returns the outcomes
        the closes finished."""
        out = []
        for key, sh in list(self._open.items()):
            if sh.setup.symbol != symbol or sh.close is None or sh.close_at > when:
                continue
            pos = sh.broker.positions.get(symbol)
            if pos is not None:
                fill = price * (1 - sign(pos.side) * self._slip(spread_frac, in_event))
                sh.broker.close(symbol, fill, when, sh.close, 1.0)
            done = self._finish(key, sh)
            if done is not None:
                out.append(done)
        for key, sh in list(self._pending.items()):
            if sh.setup.symbol != symbol or sh.created_at > when:
                continue
            del self._pending[key]
            if sh.created_at + _MARKET_TTL_S <= when:
                continue                              # no price within 60 s of the decision: lapsed
            self._start(key, sh, price, when, spread_frac)
        return out

    def _slip(self, spread_frac, in_event: bool = False) -> float:
        """The entry slippage (times event_slip_mult for a close inside a release window) plus half the
        spread when it is known, as Book's close rule."""
        bps = self._costs["entry_slippage_bps"] * (self._costs["event_slip_mult"] if in_event else 1.0)
        spread = _spread(spread_frac)
        return bps / 1e4 + (spread / 2 if spread is not None else 0.0)

    def _expire(self, when: float) -> None:
        for key, sh in list(self._pending.items()):
            if sh.created_at + _MARKET_TTL_S <= when:
                del self._pending[key]
        for tid, t in list(self._seen.items()):
            if when - t >= self._ttl_s:
                del self._seen[tid]

    def _start(self, key: int, sh: _Shadow, price: float, when: float, spread_frac) -> None:
        """Open the shadow trade: the next price plus entry slippage, the default-basis stop widened to the
        base floor from the fill, leverage 1 and $1,000, never rejected. With _SHADOW_MAX shadows open the
        setup is left out (counted in left_out), so every shadow that opens is followed to its end."""
        setup = sh.setup
        if len(self._open) >= _SHADOW_MAX:
            self.left_out += 1
            if self.left_out == 1 or self.left_out % 1_000 == 0:        # 60,000 times in a replayed month
                log.warning("shadow run: full with %d open shadow trades; %s left out so far", len(self._open),
                            f"{self.left_out:,} setup{'' if self.left_out == 1 else 's'}")
            return
        s = sign(setup.side)
        fill = price * (1 + s * self._slip(spread_frac))
        raw = _pos(_stop_of(setup, self._basis))
        mmr = _num(self._mmr.get(setup.symbol))
        stop = None
        if raw is not None:
            stop = widen_stop(setup.side, fill, raw, setup.atr, self._basis, self._strategy, self._risk,
                              self._costs, spread_frac)
            stop = raw if stop is None else stop
        if mmr is None or not 0 < mmr < 1:
            log.warning("shadow run: %s not traded: no usable maintenance margin for %s", setup.trigger_id,
                        setup.symbol)
            return
        if stop is None or not s * (fill - stop) > 0:
            log.info("shadow run: %s not traded: no usable stop on the losing side of the fill", setup.trigger_id)
            return
        plan = self._plan(setup, price, fill, stop, mmr)
        broker = PerpsPaperBroker(_SHADOW_NAME, self._costs, _SHADOW_EQUITY, self._mmr)
        partial_px, partial_pct = _partial(self._exits_cfg, setup, plan)
        pos = broker.open(plan, setup, when, partial_px=partial_px, partial_pct=partial_pct)
        if isinstance(pos, Reject):
            log.info("shadow run: %s not traded: %s", setup.trigger_id, pos.reason)
            return
        sh.broker = broker
        self._open[key] = sh

    def _plan(self, setup: Setup, ref: float, fill: float, stop: float, mmr: float) -> Plan:
        """The shadow plan: plan_trade's step-4 arithmetic at leverage 1 and $1,000, taker entry."""
        s = sign(setup.side)
        taker = self._costs["taker_fee"]
        stop_fill = stop * (1 - s * self._costs["stop_slippage_bps"] / 1e4)
        qty = _SHADOW_NOTIONAL / fill
        fees = _SHADOW_NOTIONAL * taker + qty * stop_fill * taker
        planned = qty * s * (fill - stop_fill) + fees
        cost = fees + qty * abs(stop - stop_fill) + qty * abs(fill - ref)
        return Plan(symbol=setup.symbol, side=setup.side, leverage=1.0, margin=_SHADOW_NOTIONAL,
                    notional=_SHADOW_NOTIONAL, qty=qty, fill=fill, stop=stop, stop_fill=stop_fill,
                    liq_price=liquidation_price(setup.side, fill, 1.0, mmr), fees_est=fees, planned_loss=planned,
                    r_dist=abs(fill - stop), cost_usd=cost, cost_r=cost / planned, cap=0.0, basis=self._basis,
                    maker=False)

    def _finish(self, key: int, sh: _Shadow) -> ShadowOutcome | None:
        """Record the outcome of a shadow whose position is fully closed."""
        self._open.pop(key, None)
        rows = sh.broker.recent_positions(1) if sh.broker is not None else []
        if not rows:
            return None
        row, setup = rows[0], sh.setup
        features = copy.deepcopy(setup.features) if isinstance(setup.features, dict) else {}
        features["books"] = copy.deepcopy(sh.books)
        outcome = ShadowOutcome(
            trigger_id=setup.trigger_id, symbol=setup.symbol, side=setup.side, kind=setup.kind,
            ts=_num(setup.ts) if _num(setup.ts) is not None else sh.created_at,
            score=_num(setup.score), opened_at=row.opened_at, closed_at=row.closed_at, entry=row.entry,
            exit=row.exit, net_r=row.r_multiple, reason=row.reason, mfe_r=row.mfe_r, mae_r=row.mae_r,
            blockers=list(setup.blockers or {}), verdicts=dict(sh.verdicts),
            components=dict(setup.components or {}), features=features)
        if self._store is not None:
            self._store.record_shadow(outcome)
        return outcome
