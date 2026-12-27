"""The paper broker: the only code that changes or saves a perps position (docs/PERPS_SPEC.md 6.10).

Nothing here places, signs or holds a real order. Every fill is modelled from the prices the broker is
shown, worst case first, and every position change reaches the store in one call (one transaction), so a
restart rebuilds exactly the book it left. Decisions use the timestamps passed in; the injected clock is
never read. A store write that fails leaves the position as it was before the call, and the error goes up.

Choices the spec leaves open (each is the cautious reading):
  * `marks` in equity() maps a symbol to (price, time of that price).
  * "The last price" a stop move is judged against is the newest price the broker checked for the
    position: a closed bar's close (dated at the bar's end) or a tick range (dated at the tick), whichever
    is newer. For a tick range the adverse extreme counts (the low for a long), so a stop never lands
    where trades already printed. With no price checked yet, a stop move is refused.
  * In one apply() call, a refused stop move also drops the stop_breakeven and event_protect flags, which
    describe that move (the exit manager offers them again on the next bar); trend_flip still counts.
  * A liquidation price that funding moved inside the stop is honoured: a bar or tick that reaches it
    without reaching the stop is a liquidation.
  * Funding that uses up the margin is a liquidation at the settlement mark (the margin-form price is
    then beyond the mark). The payment, the closed piece and its fill reach the store in one call, so
    they land together or not at all: a failed write leaves the position unpaid, and the settlement
    replays. A position whose margin is already gone (in a file written before the two were one write)
    is liquidated by the next price check.
  * check_tick moves the water marks in memory only: the next write saves them, and the closed 1m bar,
    which covers the same ticks, moves them again after a restart.
  * free_margin() also subtracts each open position's unallocated funding_paid. The spec's formula
    (margin + fees_paid) leaves out that its own funding rule takes funding from the posted margin;
    read literally, paying funding would raise free margin by the payment.
  * Memory stays bounded: the newest 1000 finished positions for recent_positions (RiskGate asks for at
    most 1000) and the pieces closed in the 49 hours before the newest one for day_net (a local day is
    at most 25 hours long). restore() reads every closed piece of the book once.
"""
from __future__ import annotations

import bisect
import copy
import logging
import math
import time
from collections import deque
from collections.abc import Mapping
from datetime import datetime
from datetime import time as dtime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ctmc.perps import risk
from ctmc.perps.models import (EXIT_REASONS, SIDES, STOP_REASONS, Action, Bar, ClosedTrade, Plan, Position,
                               Reject, Setup, StoreError, sign)

if TYPE_CHECKING:
    from ctmc.perps.store import PerpsStore

__all__ = ["PerpsPaperBroker"]

log = logging.getLogger(__name__)

_FLAGS = ("stop_breakeven", "trend_flip", "event_protect")
_FULL = 1.0 - 1e-12            # a fraction this close to 1 closes the whole position, so no dust stays open
_EPS_USD = 1e-9                # the margin check forgives float noise of a billionth of a dollar
_KEEP_FINISHED = 1000          # combined rows kept for recent_positions
_DAY_WINDOW_S = 49 * 3600      # closed pieces kept for day_net, counted back from the newest one
_DAY_KEEP_MAX = 20_000
_STOPS_KEPT = 64               # stop history rows kept per position (Position.stops), newest last
_VENUE_MAX, _KIND_MAX, _TRIGGER_MAX, _BASIS_MAX, _BOOK_MAX = 64, 32, 128, 16, 64
_EXTRA_KEYS, _EXTRA_KEY_MAX, _EXTRA_TEXT_MAX = 16, 32, 200      # bounds on a caller's extra meta for a close
_OWN_META = frozenset({"r_usd", "cost_usd", "cost_r", "cap", "basis", "maker", "notional", "venue",
                       "event_protect", "late_gap", "funding_exhausted", "pieces"})   # trade meta the broker writes
_RESTORE_POSITIVE = ("entry", "qty", "qty0", "stop")
_RESTORE_FINITE = ("opened_at", "margin", "liq_price", "r_usd", "r_dist", "fees_paid", "funding_paid",
                   "high_water", "low_water", "funding_ts", "partial_pct")


# --------------------------------------------------------------------------------------------- #
# small helpers

def _num(x: Any) -> float | None:
    """x as a finite float, else None: bool, text and None are not numbers here."""
    if type(x) is float:                # the common case, decided exactly as below without the checks
        return x if math.isfinite(x) else None
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        v = float(x)
    except OverflowError:
        return None
    return v if math.isfinite(v) else None


def _pos_num(x: Any) -> float | None:
    v = _num(x)
    return v if v is not None and v > 0 else None


def _clean(text: Any, limit: int) -> str:
    """Untrusted text as plain printable characters, at most `limit` of them (control characters go)."""
    if not isinstance(text, str):
        return ""
    return "".join(ch for ch in text[:limit * 8] if ch.isprintable())[:limit]


def _caller_meta(meta: Any) -> tuple[dict, list[str]]:
    """A caller's extra keys for a closed piece, cleaned like untrusted text: at most 16 plain keys of at
    most 32 characters, each holding true/false, None, a finite number or plain text of at most 200
    characters (any other value is left out). A key the broker writes itself (_OWN_META) is never taken;
    those come back as the second item. ValueError for meta that is not a mapping."""
    if meta is None:
        return {}, []
    if not isinstance(meta, Mapping):
        raise ValueError(f"meta must map extra keys to values, got {type(meta).__name__}")
    out: dict[str, Any] = {}
    refused: list[str] = []
    for key, value in meta.items():
        if len(out) >= _EXTRA_KEYS:
            break
        name = _clean(key, _EXTRA_KEY_MAX)
        if not name or name in out:
            continue
        if name in _OWN_META:
            refused.append(name)
        elif value is None or isinstance(value, bool):
            out[name] = value
        elif isinstance(value, str):
            out[name] = _clean(value, _EXTRA_TEXT_MAX)
        else:
            number = _num(value)
            if number is not None:
                out[name] = number
    return out, refused


def _usd(x: float) -> str:
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def _through(s: int, px: float, level: float) -> bool:
    """px is at or beyond `level` against a position of side s (at or below it for a long)."""
    return s * (level - px) >= 0


def _add_exact(partials: list[float], x: float) -> None:
    """Add x to an exact running sum kept as non-overlapping partials (Shewchuk), so a total never depends
    on the order pieces arrive in and math.fsum(partials) equals math.fsum of every value added."""
    i = 0
    for y in partials:
        if abs(x) < abs(y):
            x, y = y, x
        hi = x + y
        lo = y - (hi - x)
        if lo:
            partials[i] = lo
            i += 1
        x = hi
    partials[i:] = [x]


def _fsum(values) -> float:
    try:
        return math.fsum(values)
    except (OverflowError, ValueError):
        return math.nan


def _setting(costs: Mapping, key: str, lo: float, hi: float, *, closed: bool = False) -> float:
    if key not in costs:
        raise ValueError(f"costs.{key} is missing")
    v = _num(costs[key])
    if v is None or v < lo or v > hi or (v == hi and not closed):
        bound = "]" if closed else ")"
        raise ValueError(f"costs.{key} must be a number in [{lo}, {hi}{bound}, got {costs[key]!r}")
    return v


def _bar_prices(bar: Any) -> tuple[int, float, float, float, float] | None:
    """(t, o, h, l, c) of a closed 1m bar that can be trusted, else None (a bar still forming, prices that
    are not positive numbers, a high below the body, a low above it, or a time off the minute)."""
    if getattr(bar, "closed", None) is not True:
        return None
    t = getattr(bar, "t", None)
    if isinstance(t, bool) or not isinstance(t, (int, float)):
        return None
    try:
        if not math.isfinite(t) or t != int(t) or int(t) % 60:
            return None
    except (OverflowError, ValueError):
        return None
    o, h, l, c = (_pos_num(getattr(bar, k, None)) for k in ("o", "h", "l", "c"))
    if o is None or h is None or l is None or c is None:
        return None
    if l > min(o, c) or h < max(o, c):
        return None
    return int(t), o, h, l, c


_ATOMIC = (str, int, float, bool, type(None))


def _plain_copy(x, seen: set):
    """copy.deepcopy of a tree of dicts and lists holding str, int, float, bool or None: atoms are shared
    as deepcopy shares them. Raises _NotPlain on anything else, or on a container met twice (deepcopy
    keeps such a share, this copy would not)."""
    t = type(x)
    if t in _ATOMIC:
        return x
    if t is dict or t is list:
        if id(x) in seen:
            raise _NotPlain
        seen.add(id(x))
        if t is dict:
            return {(k if type(k) in _ATOMIC else _not_plain()): _plain_copy(v, seen) for k, v in x.items()}
        return [_plain_copy(v, seen) for v in x]
    raise _NotPlain


class _NotPlain(Exception):
    pass


def _not_plain():
    raise _NotPlain


def _snapshot(pos: Position) -> dict:
    state = dict(pos.__dict__)
    try:
        state["meta"] = _plain_copy(pos.meta, set())     # the usual meta, copied without deepcopy's overhead
    except _NotPlain:
        state["meta"] = copy.deepcopy(pos.meta)
    return state


def _rollback(pos: Position, state: dict) -> None:
    pos.__dict__.clear()
    pos.__dict__.update(state)


def _clean_stops(rows: Any) -> list[tuple[float, float, str]]:
    """The readable tail of a saved stop history: rows of [time, positive stop, stop reason] in time order.
    An unreadable or out-of-order row ends what can be trusted, so only the rows after it count."""
    out: list[tuple[float, float, str]] = []
    for row in rows if isinstance(rows, list) else []:
        ok = isinstance(row, (list, tuple)) and len(row) == 3
        when, stop = (_num(row[0]), _pos_num(row[1])) if ok else (None, None)
        reason = row[2] if ok else None
        if when is None or stop is None or reason not in STOP_REASONS or (out and when < out[-1][0]):
            out = []
            continue
        out.append((when, stop, reason))
    return out


def _stop_history(pos: Position) -> list[tuple[float, float, str]] | None:
    """When each stop was in force, oldest first; None when that cannot be known. A position saved before
    the history existed has an empty one: an unmoved stop was then the initial stop from the open, a
    moved one is unknown. A history whose newest row is not the current stop is not trusted."""
    if not pos.stops:
        if pos.stop == pos.initial_stop and pos.stop_reason == "stop_initial":
            return [(float(pos.opened_at), float(pos.stop), "stop_initial")]
        return None
    rows = _clean_stops(pos.stops)
    if not rows or rows[-1][1] != pos.stop:
        return None
    return rows


def _stop_at(history: list[tuple[float, float, str]] | None, when: float) -> tuple[float, float, str] | None:
    """The history row in force at `when` (the newest at or before it), or None when the history does not
    reach back that far or is unknown."""
    if not history:
        return None
    i = bisect.bisect_right([row[0] for row in history], when)
    return history[i - 1] if i else None


def _extend(pos: Position, s: int, best: float, worst: float) -> None:
    """Move the water marks to the best and worst prices seen (before any fill is evaluated)."""
    if s * (best - pos.high_water) > 0:
        pos.high_water = best
    if s * (pos.low_water - worst) > 0:
        pos.low_water = worst


def _excursions(pos: Position) -> tuple[float | None, float | None]:
    """Best and worst excursion since entry in R, from the water marks (the exit bar included)."""
    r_dist = _pos_num(pos.r_dist)
    if r_dist is None:
        return None, None
    s = sign(pos.side)
    hw, lw = _num(pos.high_water), _num(pos.low_water)
    mfe = _num(s * (hw - pos.entry) / r_dist) if hw is not None else None
    mae = _num(s * (lw - pos.entry) / r_dist) if lw is not None else None
    return mfe, mae


def _row_key(row: ClosedTrade) -> tuple:
    return (row.closed_at, row.opened_at, row.id)


def _piece_no(trade: Any) -> int:
    piece = getattr(trade, "piece", None)
    return piece if isinstance(piece, int) and not isinstance(piece, bool) else 0


def _close_time(trade: Any) -> float:
    when = _num(getattr(trade, "closed_at", None))
    return when if when is not None else -math.inf


def _restore_problem(pos: Any) -> str | None:
    """Why a stored open position cannot be traded on, or None when it can."""
    if not isinstance(pos, Position):
        return "it is not a position"
    if not isinstance(pos.id, str) or not pos.id:
        return "it has no id"
    if not isinstance(pos.symbol, str) or not pos.symbol:
        return "it has no symbol"
    if pos.side not in SIDES:
        return f"unknown side {pos.side!r}"
    for name in _RESTORE_POSITIVE:
        if _pos_num(getattr(pos, name, None)) is None:
            return f"{name} is not a positive number"
    for name in _RESTORE_FINITE:
        if _num(getattr(pos, name, None)) is None:
            return f"{name} is not a number"
    leverage = _num(pos.leverage)
    if leverage is None or leverage < 1:
        return "its leverage is below 1"
    if pos.partial_px is not None and _pos_num(pos.partial_px) is None:
        return "its partial target is not a positive number"
    if not 0 <= pos.partial_pct <= 1:
        return "its partial share is outside 0..1"
    checked = _num(pos.checked_t)
    if checked is None or checked != int(checked):
        return "checked_t is not a whole number"
    return None


class _Pieces:
    """The closed pieces of one position folded into exactly what its combined row needs, the way
    stats._combine builds it, so memory stays small however many pieces there are. Sums are exact."""

    __slots__ = ("count", "top", "ident", "score", "entry", "leverage", "reason", "first_exit", "last_exit",
                 "gross", "fees", "funding", "net", "net_known", "qty", "margin", "pq", "qx", "opened", "closed",
                 "mfe", "mae", "meta", "r_usd", "cost_usd")

    def __init__(self) -> None:
        self.count = 0
        self.top = 0
        self.ident: tuple = ()
        self.score = 0.0
        self.entry: float | None = None
        self.leverage: float | None = None
        self.reason = ""
        self.first_exit: float | None = None
        self.last_exit: float | None = None
        self.gross: list[float] = []
        self.fees: list[float] = []
        self.funding: list[float] = []
        self.net: list[float] = []
        self.net_known = True
        self.qty: list[float] = []
        self.margin: list[float] = []
        self.pq: list[float] = []
        self.qx: list[float] = []
        self.opened = math.inf
        self.closed = -math.inf
        self.mfe: float | None = None
        self.mae: float | None = None
        self.meta: dict = {}
        self.r_usd: float | None = None
        self.cost_usd: float | None = None

    def add(self, trade: ClosedTrade) -> None:
        """Fold in the next piece (pieces come in piece order)."""
        exit_px, qty = _num(trade.exit), _num(trade.qty)
        if self.count == 0:
            self.ident = (trade.id, trade.variant, trade.symbol, trade.side, trade.kind, trade.trigger_id)
            score = _num(trade.score)
            self.score = score if score is not None else 0.0
            self.first_exit = exit_px
        self.count += 1
        self.top = max(self.top, _piece_no(trade))
        self.reason = trade.reason
        if self.entry is None:
            self.entry = _num(trade.entry)
        if self.leverage is None:
            self.leverage = _num(trade.leverage)
        for parts, value in ((self.gross, trade.gross), (self.fees, trade.fees), (self.funding, trade.funding),
                             (self.margin, trade.margin)):
            v = _num(value)
            if v is not None:
                _add_exact(parts, v)
        net = _num(trade.net)
        if net is None:
            self.net_known = False
        else:
            _add_exact(self.net, net)
        if qty is not None:
            _add_exact(self.qty, qty)
            if qty > 0 and exit_px is not None:
                _add_exact(self.pq, qty)
                _add_exact(self.qx, qty * exit_px)
        if exit_px is not None:
            self.last_exit = exit_px
        opened, closed = _num(trade.opened_at), _num(trade.closed_at)
        if opened is not None:
            self.opened = min(self.opened, opened)
        if closed is not None:
            self.closed = max(self.closed, closed)
        mfe, mae = _num(trade.mfe_r), _num(trade.mae_r)
        if mfe is not None:
            self.mfe = mfe
        if mae is not None:
            self.mae = mae
        meta = trade.meta if isinstance(trade.meta, dict) else {}
        self.meta.update(copy.deepcopy(meta))
        if self.r_usd is None:
            self.r_usd = _pos_num(meta.get("r_usd"))
        if self.cost_usd is None:
            cost = _num(meta.get("cost_usd"))
            self.cost_usd = cost if cost is not None and cost >= 0 else None

    def combined(self) -> ClosedTrade:
        """One row for the whole position (piece 0): sums over the pieces, the final piece's reason,
        r_multiple = net / r_usd, the qty-weighted exit and meta["pieces"]."""
        meta = dict(self.meta)
        for key, value in (("r_usd", self.r_usd), ("cost_usd", self.cost_usd)):
            if value is None:
                meta.pop(key, None)
            else:
                meta[key] = value
        meta["pieces"] = self.count
        net = _fsum(self.net)
        r = _num(net / self.r_usd) if self.net_known and self.r_usd is not None else None
        if self.count == 1:
            exit_px = self.first_exit
        else:
            total = _fsum(self.pq)
            exit_px = _num(_fsum(self.qx) / total) if self.pq and total > 0 else None
            if exit_px is None:
                exit_px = self.last_exit
        pos_id, variant, symbol, side, kind, trigger_id = self.ident
        return ClosedTrade(
            id=pos_id, variant=variant, symbol=symbol, side=side,
            opened_at=self.opened if self.opened < math.inf else math.nan,
            closed_at=self.closed if self.closed > -math.inf else math.nan,
            entry=self.entry if self.entry is not None else math.nan,
            exit=exit_px if exit_px is not None else math.nan, qty=_fsum(self.qty),
            leverage=self.leverage if self.leverage is not None else math.nan, margin=_fsum(self.margin),
            gross=_fsum(self.gross), fees=_fsum(self.fees), funding=_fsum(self.funding), net=net, r_multiple=r,
            reason=self.reason, score=self.score, kind=kind, mfe_r=self.mfe, mae_r=self.mae, partial=False,
            piece=0, trigger_id=trigger_id, meta=meta)


# --------------------------------------------------------------------------------------------- #
# the broker

def paper_topups(nets, start: float, below: float | None, amount: float) -> float:
    """Paper money added to a book so far: after each close, one `amount` at a time until start + top-ups +
    realized is back at `below` or more. Worked out from the closed results alone (oldest first), so a
    restart finds the same figure and nothing extra is stored. `below` None = never."""
    return math.fsum(usd for _, usd in paper_refills(((0.0, net) for net in nets), start, below, amount))


def paper_refills(closed, start: float, below: float | None, amount: float) -> list[tuple[float, float]]:
    """The same money by when it came: (time, dollars) of each top-up, from (time, net) of the closed results,
    oldest first."""
    total, realized, out = 0.0, 0.0, []
    for ts, net in closed:
        realized += net
        added = topup(start + total + realized, below, amount)
        if added:
            total += added
            out.append((ts, added))
    return out


def topup(cash: float, below: float | None, amount: float) -> float:
    """What brings an account back to `below` or more, one `amount` at a time; 0 while it is there. None = never."""
    return 0.0 if below is None or cash >= below else math.ceil((below - cash) / amount) * amount


class PerpsPaperBroker:
    """One book's paper positions (isolated margin, at most one per symbol), their fills and their money.

    Only this class changes a Position, and with a store attached it saves every change in one call, so
    the store always holds what the broker holds. Without a store everything works the same in memory
    (backtests and shadow books)."""

    def __init__(self, variant: str, costs: dict, starting_equity: float, mmr: dict[str, float],
                 store: PerpsStore | None = None, clock=time.time, *,
                 refill_below: float | None = None, refill_usd: float = 1000.0):
        if not isinstance(variant, str) or not variant or _clean(variant, _BOOK_MAX) != variant:
            raise ValueError(f"the book needs a short plain name, got {variant!r}")
        if not isinstance(costs, Mapping):
            raise ValueError("costs must be a mapping (the perps costs section)")
        self._taker = _setting(costs, "taker_fee", 0.0, 1.0)
        self._maker = _setting(costs, "maker_fee", 0.0, 1.0)
        self._stop_slip = _setting(costs, "stop_slippage_bps", 0.0, 1e4) / 1e4
        self._overshoot = _setting(costs, "overshoot_frac", 0.0, 1.0, closed=True)
        self._event_mult = _setting(costs, "event_slip_mult", 1.0, 1000.0, closed=True)
        funding = costs.get("funding", True)
        if not isinstance(funding, bool):
            raise ValueError(f"costs.funding must be true or false, got {funding!r}")
        equity = _pos_num(starting_equity)
        if equity is None:
            raise ValueError(f"starting equity must be a positive number, got {starting_equity!r}")
        if not isinstance(mmr, Mapping):
            raise ValueError("mmr must map each symbol to its maintenance margin rate")
        rates: dict[str, float] = {}
        for symbol, rate in mmr.items():
            v = _num(rate)
            if not isinstance(symbol, str) or v is None or not 0 < v < 1:
                raise ValueError(f"the maintenance margin of {symbol!r} must be above 0 and below 1, got {rate!r}")
            rates[symbol] = v
        if not callable(clock):
            raise ValueError("clock must be callable")
        self.variant = variant
        self.costs = dict(costs)
        self.starting_equity = equity
        if refill_below is not None and _pos_num(refill_below) is None or _pos_num(refill_usd) is None:
            raise ValueError("a refill needs a positive floor and a positive amount")
        self._refill_below, self._refill_usd = refill_below, float(refill_usd)
        self.topups = 0.0                  # paper money added so far: part of equity, never of realized
        self.mmr = rates
        self.store = store
        self.positions: dict[str, Position] = {}
        self.realized = 0.0
        self._clock = clock                # kept for the contract: every decision uses the time passed in
        self._funding = funding
        self._parts: list[float] = []      # realized as an exact sum
        self._finished: list[ClosedTrade] = []          # combined rows, oldest first
        self._open_pieces: dict[str, _Pieces] = {}      # pieces of positions still open, by position id
        self._day: deque[tuple[float, float]] = deque(maxlen=_DAY_KEEP_MAX)   # (closed_at, net)
        self._day_newest = -math.inf
        self._last: dict[str, tuple[float, float, float]] = {}   # symbol -> (lo, hi, time) last checked

    # ----------------------------------------------------------------------------------- reading

    def equity(self, marks: dict[str, tuple[float, float]], now: float, max_age_s: float) -> float | None:
        """starting_equity + realized + the open positions at their marks, less their unallocated fees and
        funding. None when an open position's mark (price, time) is missing, unusable or older than
        max_age_s: that sample is skipped rather than guessed."""
        t_now = _num(now)
        if t_now is None:
            raise ValueError(f"now must be a time, got {now!r}")
        if isinstance(max_age_s, bool) or not isinstance(max_age_s, (int, float)) or not max_age_s >= 0:
            raise ValueError(f"max_age_s must be zero or more, got {max_age_s!r}")
        terms = [self.starting_equity, self.topups, *self._parts]
        for symbol, pos in self.positions.items():
            mark = marks.get(symbol) if isinstance(marks, Mapping) else None
            if not isinstance(mark, (tuple, list)) or len(mark) != 2:
                return None
            px, when = _pos_num(mark[0]), _num(mark[1])
            if px is None or when is None or t_now - when > max_age_s:
                return None
            terms += [pos.unrealized(px), -pos.fees_paid, -pos.funding_paid]
        return _fsum(terms)

    def free_margin(self) -> float:
        """starting_equity + realized - what the open positions hold or already spent: margin, unallocated
        entry fees and unallocated funding. Funding is paid out of the posted margin, so without its own
        term a payment would come back as free margin (and received funding, which sits in the margin,
        would be counted as spent): the cash left minus the margin still posted is the honest figure."""
        terms = [self.starting_equity, self.topups, *self._parts]
        for pos in self.positions.values():
            terms += [-pos.margin, -pos.fees_paid, -pos.funding_paid]
        return _fsum(terms)

    def day_net(self, now: float, tz: str) -> float:
        """Net of the pieces closed since local midnight in `tz` (a DST day is 23 or 25 hours long)."""
        t_now = _num(now)
        if t_now is None:
            raise ValueError(f"now must be a time, got {now!r}")
        try:
            zone = ZoneInfo(tz)
        except (KeyError, ValueError, OSError, TypeError) as exc:
            raise ValueError(f"unknown time zone {tz!r}") from exc
        try:
            local = datetime.fromtimestamp(t_now, zone)
            midnight = datetime.combine(local.date(), dtime(0), tzinfo=zone).timestamp()
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"no local day for time {now!r}") from exc
        return _fsum(net for closed_at, net in self._day if midnight <= closed_at <= t_now)

    def open_risk(self, symbol: str | None = None, side: str | None = None) -> float:
        """risk.open_risk summed over the open positions that match; inf when any of them is unusable."""
        if side is not None and side not in SIDES:
            raise ValueError(f"unknown side {side!r}")
        risks = [risk.open_risk(pos, self.costs) for sym, pos in self.positions.items()
                 if (symbol is None or sym == symbol) and (side is None or pos.side == side)]
        if any(not math.isfinite(v) for v in risks):
            return math.inf
        return _fsum(risks)

    def recent_positions(self, n: int = 20) -> list[ClosedTrade]:
        """One combined row (piece 0) per finished position, newest last; a position still open after a
        partial is not finished. Copies, so a caller cannot change the book's history."""
        try:
            k = int(n)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"n must be a whole number, got {n!r}") from exc
        if k <= 0:
            return []
        return [copy.deepcopy(row) for row in self._finished[-k:]]

    def recent_on(self, symbol: str, side: str, since: float) -> list[ClosedTrade]:
        """The finished positions of one symbol and side closed at or after `since`, newest first. The
        book's own rows, not copies (this is asked at every decision): read them, never change them."""
        out = []
        for row in reversed(self._finished):
            if row.closed_at < since:
                break
            if row.symbol == symbol and row.side == side:
                out.append(row)
        return out

    # ----------------------------------------------------------------------------------- restart

    def restore(self) -> None:
        """Rebuild the book from the store after a restart: its open positions, realized and its closed
        pieces (for piece numbers, day_net and recent_positions). Nothing changes unless every read works;
        a row that cannot be traded on stops the desk with StoreError rather than vanish."""
        if self.store is None:
            return
        mine: dict[str, Position] = {}
        for pos in self.store.positions(self.variant):
            if getattr(pos, "variant", None) != self.variant:
                continue
            problem = _restore_problem(pos)
            if problem is not None:
                raise StoreError(f"open position {getattr(pos, 'id', '?')!r} of book {self.variant} cannot be "
                                 f"used ({problem}); fix or remove that row before the desk starts")
            if pos.symbol in mine:
                raise StoreError(f"book {self.variant} has two open {pos.symbol} positions in the store "
                                 f"({mine[pos.symbol].id} and {pos.id}); remove one before the desk starts")
            mine[pos.symbol] = pos
        trades = [t for t in self.store.trades(variant=self.variant)
                  if getattr(t, "variant", None) == self.variant and isinstance(getattr(t, "id", None), str)]
        realized = _num(self.store.realized(self.variant))
        if realized is None:
            raise StoreError(f"the realized result of book {self.variant} in the store is not a usable number")

        for pos in mine.values():          # normalise what JSON may have widened
            pos.checked_t = int(pos.checked_t)
            if not isinstance(pos.meta, dict):
                pos.meta = {}
            if not isinstance(pos.stops, list):
                pos.stops = []             # read as a history that is not known (_stop_history)
        open_ids = {pos.id for pos in mine.values()}
        groups: dict[str, list[ClosedTrade]] = {}
        for trade in trades:
            groups.setdefault(trade.id, []).append(trade)
        finished: list[ClosedTrade] = []
        open_pieces: dict[str, _Pieces] = {}
        for pos_id, group in groups.items():
            fold = _Pieces()
            for trade in sorted(group, key=lambda t: (_piece_no(t), _close_time(t))):
                fold.add(trade)
            if pos_id in open_ids:
                open_pieces[pos_id] = fold
            else:
                finished.append(fold.combined())
        finished.sort(key=_row_key)
        parts: list[float] = []
        for trade in trades:
            net = _num(trade.net)
            if net is not None:
                _add_exact(parts, net)

        self.positions.clear()
        self.positions.update(mine)
        self._open_pieces = open_pieces
        self._finished = finished[-_KEEP_FINISHED:]
        self._parts = parts if _fsum(parts) == realized else [realized]
        self.realized = realized
        nets = [net for t in sorted(trades, key=_close_time) if (net := _num(t.net)) is not None]
        self.topups = paper_topups(nets, self.starting_equity, self._refill_below, self._refill_usd)
        self._day.clear()
        self._day_newest = -math.inf
        for trade in sorted(trades, key=_close_time):
            self._remember_day(trade.closed_at, trade.net)
        self._last.clear()

    # ----------------------------------------------------------------------------------- opening

    def open(self, plan: Plan, setup: Setup, ts: float, *, partial_px: float | None = None,
             partial_pct: float = 0.0, venue: str = "") -> Position | Reject:
        """Open the plan's position at plan.fill. Reject `symbol_open` or `margin` for what the book cannot
        take; ValueError for a plan or setup that cannot make a position at all (a broken caller)."""
        side, symbol = getattr(plan, "side", None), getattr(plan, "symbol", None)
        if side not in SIDES:
            raise ValueError(f"the plan has no usable side ({side!r})")
        if not isinstance(symbol, str) or not symbol:
            raise ValueError(f"the plan has no usable symbol ({symbol!r})")
        if getattr(setup, "symbol", None) != symbol or getattr(setup, "side", None) != side:
            raise ValueError("the setup and the plan are for different trades")
        when = _num(ts)
        if when is None:
            raise ValueError(f"the open needs a usable time, got {ts!r}")
        fill, stop, qty = _pos_num(plan.fill), _pos_num(plan.stop), _pos_num(plan.qty)
        margin, notional, loss = _pos_num(plan.margin), _pos_num(plan.notional), _pos_num(plan.planned_loss)
        leverage = _num(plan.leverage)
        for name, value in (("fill", fill), ("stop", stop), ("qty", qty), ("margin", margin),
                            ("notional", notional), ("planned_loss", loss)):
            if value is None:
                raise ValueError(f"plan.{name} must be a positive number, got {getattr(plan, name)!r}")
        if leverage is None or leverage < 1:
            raise ValueError(f"plan.leverage must be 1 or more, got {plan.leverage!r}")
        s = sign(side)
        if s * (fill - stop) <= 0:
            raise ValueError(f"the stop {stop} is not on the losing side of the fill {fill} for a {side}")
        mmr = self.mmr.get(symbol)
        if mmr is None:
            raise ValueError(f"no maintenance margin is set for {symbol}")
        liq = risk.liquidation_price(side, fill, leverage, mmr)
        target = None
        if partial_px is not None:      # kept as given: a level target the fill already passed fills next check
            target = _pos_num(partial_px)
            if target is None:
                raise ValueError(f"the partial target must be a positive number, got {partial_px!r}")
        pct = _num(partial_pct)
        if pct is None or not 0 <= pct <= 1:
            raise ValueError(f"partial_pct must be in 0..1, got {partial_pct!r}")

        if symbol in self.positions:
            return Reject("symbol_open", f"{symbol} already has an open position in this book")
        fee = notional * (self._maker if plan.maker is True else self._taker)
        need, free = margin + fee, self.free_margin()
        if not need <= free + _EPS_USD:
            return Reject("margin", f"not enough free margin: this trade needs {_usd(need)} (margin plus the "
                                    f"entry fee) and {_usd(free)} is free")

        score = _num(getattr(setup, "score", None))
        kind = _clean(getattr(setup, "kind", ""), _KIND_MAX)
        pos = Position(
            id=f"{self.variant}-{symbol}-{int(when * 1000)}", variant=self.variant, symbol=symbol, side=side,
            opened_at=when, entry=fill, qty=qty, leverage=leverage, margin=margin, stop=stop, initial_stop=stop,
            liq_price=liq, r_usd=loss, r_dist=abs(fill - stop), qty0=qty, fees_paid=fee, high_water=fill,
            low_water=fill, partial_px=target, partial_pct=pct, score=score if score is not None else 0.0,
            kind=kind, trigger_id=_clean(getattr(setup, "trigger_id", ""), _TRIGGER_MAX),
            venue=_clean(venue, _VENUE_MAX), stops=[[when, stop, "stop_initial"]],
            meta={"cost_usd": _num(plan.cost_usd), "cost_r": _num(plan.cost_r), "cap": _num(plan.cap),
                  "basis": _clean(plan.basis, _BASIS_MAX), "level": _num(getattr(setup, "level", None)),
                  "target": _num(getattr(setup, "target", None)), "maker": plan.maker is True,
                  "notional": notional})
        fill_row = {"id": f"{pos.id}:0", "ts": when, "variant": self.variant, "symbol": symbol, "side": side,
                    "kind": "entry", "px": fill, "qty": qty, "fee": fee, "reason": kind or "entry"}
        if self.store is not None:
            self.store.open_position(pos, fill_row)
        self.positions[symbol] = pos
        self._last.pop(symbol, None)
        return pos

    # ----------------------------------------------------------------------------------- price checks

    def check_bar(self, symbol: str, bar: Bar, ts: float, in_event: bool = False,
                  late: bool = False) -> list[ClosedTrade]:
        """Check a closed 1m bar against the position, worst case first (spec 6.10). A minute already
        processed is skipped, so a replay changes nothing; the minute that holds a live fill is left to the
        ticks after the fill. A late bar (from a backfilled gap) is checked against the stop in force when
        its minute began (Position.stops; the open's time for the minute of the fill) and the current
        liquidation price, takes no partial and moves only the worst water mark. When that stop cannot be
        known (a history cut to its newest 64 rows, or a position saved before the history existed whose
        stop has moved), the late bar fills nothing and a warning is logged."""
        pos = self.positions.get(symbol)
        prices = _bar_prices(bar)
        when = _num(ts)
        if pos is None or prices is None or when is None:
            return []
        t, o, h, l, c = prices
        s = sign(pos.side)
        best, worst = (h, l) if s > 0 else (l, h)
        if late:
            return self._late_bar(pos, s, t, o, best, worst, when, bool(in_event))
        if t + 60 > pos.opened_at:
            self._note_price(pos.symbol, c, c, t + 60.0)
        if t <= pos.checked_t or t < pos.opened_at:
            return []
        snap = _snapshot(pos)
        _extend(pos, s, best, worst)
        pos.checked_t = t
        out = self._outcome(pos, s, o, worst, best, bool(in_event), True)
        if out is None:
            self._save(pos, snap)
            return []
        return [self._take(pos, snap, out, when)]

    def _late_bar(self, pos: Position, s: int, t: int, o: float, best: float, worst: float, when: float,
                  in_event: bool) -> list[ClosedTrade]:
        if t < pos.opened_at // 60 * 60:
            return []
        then = _stop_at(_stop_history(pos), max(float(t), pos.opened_at))
        snap = _snapshot(pos)
        moved = s * (pos.low_water - worst) > 0
        if moved:
            pos.low_water = worst        # a favourable extreme seen late never unlocks a breakeven or trail
        out = None
        if then is None:
            log.warning("book %s %s: the stop in force at the late minute %d is not known; that bar fills "
                        "nothing", self.variant, pos.symbol, t)
        else:
            out = self._outcome(pos, s, o, worst, best, in_event, False, stop=then[1])
        if out is None:
            if moved:
                self._save(pos, snap)
            return []
        return [self._take(pos, snap, out, when, {"late_gap": True},
                           stop_reason=then[2] if then is not None else None)]

    def check_tick(self, symbol: str, lo: float, hi: float, ts: float, in_event: bool = False) -> list[ClosedTrade]:
        """Check the low and high traded since the previous check with the bar rules (the touched price in
        place of the bar's extremes, the same strict rule for partials). Ticks before the fill, and ranges
        that are not positive numbers with lo <= hi, are ignored."""
        pos = self.positions.get(symbol)
        low, high, when = _pos_num(lo), _pos_num(hi), _num(ts)
        if pos is None or low is None or high is None or when is None or low > high or when < pos.opened_at:
            return []
        s = sign(pos.side)
        best, worst = (high, low) if s > 0 else (low, high)
        self._note_price(pos.symbol, low, high, when)
        snap = _snapshot(pos)
        _extend(pos, s, best, worst)
        out = self._outcome(pos, s, None, worst, best, bool(in_event), True)
        if out is None:
            return []
        return [self._take(pos, snap, out, when)]

    def check_liquidation(self, symbol: str, mark: float, ts: float) -> ClosedTrade | None:
        """Liquidate at the liquidation price when the mark is at or through it (long: mark <= liq_price),
        or at the mark when funding already used up the margin."""
        pos = self.positions.get(symbol)
        px, when = _pos_num(mark), _num(ts)
        if pos is None or px is None or when is None or when < pos.opened_at:
            return None
        s = sign(pos.side)
        exhausted = not pos.margin > 0
        if not exhausted and not _through(s, px, pos.liq_price):
            return None
        snap = _snapshot(pos)
        if s * (pos.low_water - px) > 0:
            pos.low_water = px
        if exhausted:
            return self._fill(pos, snap, px, when, "liquidation", 1.0, 0.0, liquidation=True,
                              extra={"funding_exhausted": True})
        return self._fill(pos, snap, pos.liq_price, when, "liquidation", 1.0, 0.0, liquidation=True)

    def _outcome(self, pos: Position, s: int, o: float | None, adverse: float, favourable: float,
                 in_event: bool, partial: bool,
                 stop: float | None = None) -> tuple[str, float, float, dict | None] | None:
        """The one fill a price check causes, worst case first (spec 6.10 check_bar order), as (kind, price,
        fraction, extra meta), or None. `o` is the bar's open, or None for a tick range; `stop` is the stop
        to check (a late bar's stop in force then), the current one by default."""
        if not pos.margin > 0:                     # funding used up the margin: nothing holds the position
            return ("liquidation", o if o is not None else adverse, 1.0, {"funding_exhausted": True})
        liq = pos.liq_price
        stop = pos.stop if stop is None else stop
        slip = self._stop_slip * (self._event_mult if in_event else 1.0)
        if o is not None:
            if _through(s, o, liq):                                        # 1. opens at or through liquidation
                return ("liquidation", liq, 1.0, None)
            if _through(s, o, stop):                                       # 2. opens at or through the stop
                fill = o * (1 - s * slip)
                if _through(s, fill, liq):                                 # 4. a stop fill through liquidation
                    return ("liquidation", liq, 1.0, None)
                return ("stop", fill, 1.0, None)
        if _through(s, adverse, stop):                                     # 3. the range touches the stop
            fill = stop - s * max(slip * stop, self._overshoot * max(0.0, s * (stop - adverse)))
            if _through(s, fill, liq):                                     # 4.
                return ("liquidation", liq, 1.0, None)
            return ("stop", fill, 1.0, None)
        if _through(s, adverse, liq):              # funding moved liquidation inside the stop, and it was reached
            return ("liquidation", liq, 1.0, None)
        target = pos.partial_px
        if (partial and not pos.partial_done and target is not None and pos.partial_pct > 0
                and s * (favourable - target) > 0):                        # 5. strictly through the target
            return ("partial", target, min(1.0, pos.partial_pct * pos.qty0 / pos.qty), None)
        return None

    def _take(self, pos: Position, snap: dict, out: tuple, ts: float, extra: dict | None = None,
              stop_reason: str | None = None) -> ClosedTrade:
        kind, px, fraction, more = out
        meta = dict(extra or {})
        meta.update(more or {})
        if kind == "liquidation":
            return self._fill(pos, snap, px, ts, "liquidation", 1.0, 0.0, liquidation=True, extra=meta)
        if kind == "stop":
            reason = stop_reason if stop_reason is not None else pos.stop_reason
            reason = reason if reason in STOP_REASONS else "stop_initial"
            return self._fill(pos, snap, px, ts, reason, 1.0, self._taker, extra=meta)
        pos.partial_done = True
        reason = "take_profit" if fraction >= _FULL else "partial"
        return self._fill(pos, snap, px, ts, reason, fraction, self._maker, extra=meta)

    # ----------------------------------------------------------------------------------- owner and book actions

    def close(self, symbol: str, px: float, ts: float, reason: str, fraction: float = 1.0,
              maker: bool = False, *, meta: dict | None = None) -> ClosedTrade:
        """Close `fraction` of the open qty at px (taker fee, or the maker fee for a resting order). Raises
        ValueError when the symbol has no open position or an argument is unusable: the Book drops closes
        for positions that are already gone, so reaching here without one is a caller bug.

        `meta` adds the caller's own keys to this piece's meta, saved with it (the engine marks a close it
        could not check with {"gap_unreplayable": True}). They are cleaned like untrusted text (at most 16
        keys; see _caller_meta), and a key the broker writes itself (r_usd, cost_usd, cost_r, cap, basis,
        maker, notional, venue, event_protect, late_gap, funding_exhausted, pieces) is dropped with a
        warning, never overwritten."""
        pos = self.positions.get(symbol)
        if pos is None:
            raise ValueError(f"no open {symbol} position in book {self.variant} to close")
        price, when, f = _pos_num(px), _num(ts), _num(fraction)
        if price is None:
            raise ValueError(f"the close price must be a positive number, got {px!r}")
        if when is None:
            raise ValueError(f"the close needs a usable time, got {ts!r}")
        if reason not in EXIT_REASONS or reason == "liquidation":
            raise ValueError(f"unknown close reason {reason!r} (a liquidation comes from the price checks)")
        if f is None or not 0 < f <= 1:
            raise ValueError(f"fraction must be above 0 and at most 1, got {fraction!r}")
        extra, refused = _caller_meta(meta)
        if refused:
            log.warning("book %s %s: close meta keys %s belong to the broker and were left out", self.variant,
                        pos.symbol, ", ".join(refused))
        snap = _snapshot(pos)
        if reason == "partial":
            pos.partial_done = True
        return self._fill(pos, snap, price, when, reason, f, self._maker if maker is True else self._taker,
                          extra=extra)

    def apply(self, symbol: str, actions: list[Action], ts: float) -> bool:
        """Apply the exit manager's stop moves and flags; True when the position changed (saved once).
        A move that loosens the stop, or is not strictly on the losing side of the last price checked, is
        ignored. Close actions are the Book's to queue. A stop that moves is added to Position.stops (the
        newest 64 rows kept) from the later of `ts` and the last price's time, never before the history's
        newest row, so a late bar can be checked against the stop in force then. A `stop_trail` move starts
        the trail (trail_active), and so does a `trend_flip` move that leaves the stop at or beyond the entry
        (long: stop >= entry): that stop has proven the trade, as a trail there would, so the exit manager
        allows the longer hold. A flip that only tightens a losing stop does not."""
        acts = list(actions)
        for act in acts:
            kind, reason = getattr(act, "kind", None), getattr(act, "reason", None)
            if kind == "move_stop":
                if reason not in STOP_REASONS:
                    raise ValueError(f"a stop move needs a stop reason, got {reason!r}")
            elif kind == "flag":
                if reason not in _FLAGS:
                    raise ValueError(f"unknown flag {reason!r}")
            elif kind != "close":
                raise ValueError(f"unknown action {kind!r}")
        pos = self.positions.get(symbol)
        if pos is None:
            return False
        when = _num(ts)
        s = sign(pos.side)
        snap = _snapshot(pos)
        changed = refused = False
        for act in acts:
            if act.kind != "move_stop":
                continue
            price = _pos_num(act.price)
            if price is None:
                refused = True
                continue
            if price == pos.stop:
                continue
            last = self._last.get(pos.symbol)
            adverse = None if last is None else (last[0] if s > 0 else last[1])
            if s * (price - pos.stop) < 0 or adverse is None or s * (adverse - price) <= 0:
                refused = True             # looser, no price checked yet, or at or beyond the last price
                continue
            history = [list(row) for row in _stop_history(pos) or []]
            since = max(x for x in (last[2], when, history[-1][0] if history else None) if x is not None)
            pos.stops = (history + [[since, price, act.reason]])[-_STOPS_KEPT:]     # a new list: rollback-safe
            pos.stop = price
            pos.stop_reason = act.reason
            if act.reason == "stop_trail" or (act.reason == "trend_flip" and s * (price - pos.entry) >= 0):
                pos.trail_active = True
            changed = True
        for act in acts:
            if act.kind != "flag":
                continue
            if act.reason == "trend_flip":
                if not pos.flipped:
                    pos.flipped = changed = True
            elif refused:
                continue                   # the move these flags describe did not happen
            elif act.reason == "stop_breakeven":
                if not pos.breakeven_done:
                    pos.breakeven_done = changed = True
            elif pos.meta.get("event_protect") is not True:
                pos.meta["event_protect"] = True
                changed = True
        if changed:
            self._save(pos, snap)
        return changed

    def settle_funding(self, symbol: str, rate: float, interval_h: float, mark: float,
                       ts: float) -> tuple[float, ClosedTrade | None]:
        """Pay or receive one funding settlement at T = ts: payment = qty * mark * rate * s (positive =
        paid), taken from the isolated margin, liquidation price recomputed from it, saved with funding_ts
        = T so a replayed settlement is never paid twice. It applies only if the position opened before T
        and T is after its last settlement. Margin at or below zero is a liquidation at the mark, saved in
        the same store call as the payment (a failed write leaves the position unpaid). The interval is
        already in the rate."""
        pos = self.positions.get(symbol)
        r, px, when = _num(rate), _pos_num(mark), _num(ts)
        if (pos is None or not self._funding or r is None or px is None or when is None
                or not pos.opened_at < when or not when > pos.funding_ts):
            return 0.0, None
        payment = pos.qty * px * r * sign(pos.side)
        if not math.isfinite(payment):
            return 0.0, None
        margin = pos.margin - payment
        liq = self._liq_after_funding(pos, margin)
        snap = _snapshot(pos)
        pos.funding_paid += payment
        pos.margin = margin
        pos.funding_ts = when
        pos.liq_price = liq
        if not margin > 0:
            trade = self._fill(pos, snap, px, when, "liquidation", 1.0, 0.0, liquidation=True,
                               extra={"funding_exhausted": True},
                               settlement=(when, self.variant, pos.id, pos.symbol, r, payment))
            return payment, trade
        if self.store is not None:
            try:
                self.store.record_funding(when, self.variant, pos.id, pos.symbol, r, payment, pos)
            except BaseException:
                _rollback(pos, snap)
                raise
        return payment, None

    # ----------------------------------------------------------------------------------- internals

    def _liq_after_funding(self, pos: Position, margin: float) -> float:
        mmr = self.mmr.get(pos.symbol)
        try:
            if mmr is None:
                raise ValueError(f"no maintenance margin is set for {pos.symbol}")
            return risk.liquidation_price(pos.side, pos.entry, pos.leverage, mmr, margin=margin, qty=pos.qty)
        except ValueError as exc:
            log.warning("book %s %s: liquidation price kept at %s after funding (%s)", self.variant,
                        pos.symbol, pos.liq_price, exc)
            return pos.liq_price

    def _note_price(self, symbol: str, lo: float, hi: float, when: float) -> None:
        last = self._last.get(symbol)
        if last is None or when >= last[2]:
            self._last[symbol] = (lo, hi, when)

    def _save(self, pos: Position, snap: dict) -> None:
        if self.store is None:
            return
        try:
            self.store.update_position(pos)
        except BaseException:
            _rollback(pos, snap)
            raise

    @staticmethod
    def _trade_meta(pos: Position) -> dict:
        """What every piece carries for the whole position (not the piece's share), so stats can combine
        pieces."""
        src = pos.meta if isinstance(pos.meta, dict) else {}
        meta = {"r_usd": pos.r_usd, "cost_usd": src.get("cost_usd")}
        for key in ("cost_r", "cap", "basis", "maker", "notional"):
            if key in src:
                meta[key] = src[key]
        if pos.venue:
            meta["venue"] = pos.venue
        if src.get("event_protect") is True:
            meta["event_protect"] = True
        return meta

    def _fill(self, pos: Position, snap: dict, px: float, ts: float, reason: str, fraction: float,
              fee_rate: float, *, liquidation: bool = False, extra: dict | None = None,
              settlement: tuple | None = None) -> ClosedTrade:
        """Close `fraction` of the open qty at px: one piece, one fill and one store call (spec 6.10 piece
        accounting). The position returns to `snap` if the store refuses the write. `settlement`, the
        funding payment (ts, variant, position id, symbol, rate, payment) that caused this close, is saved
        in the same call."""
        s = sign(pos.side)
        full = fraction >= _FULL
        f = 1.0 if full else fraction
        closed_qty = pos.qty if full else pos.qty * f
        margin = pos.margin if full else pos.margin * f
        fees_share = pos.fees_paid if full else pos.fees_paid * f
        funding = pos.funding_paid if full else pos.funding_paid * f
        if liquidation:
            gross, exit_fee = -margin, 0.0           # the whole isolated margin of the closed share is lost
        else:
            gross, exit_fee = closed_qty * s * (px - pos.entry), closed_qty * px * fee_rate
        fees = fees_share + exit_fee
        net = gross - fees - funding
        r_share = pos.r_usd * closed_qty / pos.qty0 if pos.qty0 else math.nan
        r = _num(net / r_share) if r_share and math.isfinite(r_share) else None
        mfe, mae = _excursions(pos)
        fold = self._open_pieces.get(pos.id)
        piece = (fold.top if fold is not None else 0) + 1
        meta = self._trade_meta(pos)
        meta.update(extra or {})
        trade = ClosedTrade(
            id=pos.id, variant=pos.variant, symbol=pos.symbol, side=pos.side, opened_at=pos.opened_at,
            closed_at=ts, entry=pos.entry, exit=px, qty=closed_qty, leverage=pos.leverage, margin=margin,
            gross=gross, fees=fees, funding=funding, net=net, r_multiple=r, reason=reason, score=pos.score,
            kind=pos.kind, mfe_r=mfe, mae_r=mae, partial=not full, piece=piece, trigger_id=pos.trigger_id,
            meta=meta)
        fill_row = {"id": f"{pos.id}:{piece}", "ts": ts, "variant": pos.variant, "symbol": pos.symbol,
                    "side": pos.side, "kind": "liquidation" if liquidation else "exit" if full else "partial",
                    "px": px, "qty": closed_qty, "fee": exit_fee, "reason": reason}
        if full:
            pos.qty = pos.margin = pos.fees_paid = pos.funding_paid = 0.0
        else:
            pos.qty -= closed_qty
            pos.margin -= margin
            pos.fees_paid -= fees_share
            pos.funding_paid -= funding
        pos.realized += net
        if self.store is not None:
            try:
                if settlement is not None:
                    self.store.record_funding(*settlement, pos, closed=(trade, fill_row))
                else:
                    self.store.close_position(trade, fill_row, None if full else pos)
            except BaseException:
                _rollback(pos, snap)
                raise
        self._book_piece(trade, full)
        if full:
            if self.positions.get(pos.symbol) is pos:
                del self.positions[pos.symbol]
            self._last.pop(pos.symbol, None)
        return trade

    def _book_piece(self, trade: ClosedTrade, full: bool) -> None:
        """Book-wide bookkeeping for a piece the store accepted: realized, day_net and the combined rows."""
        _add_exact(self._parts, trade.net)
        self.realized = _fsum(self._parts)
        self.topups += topup(self.starting_equity + self.topups + self.realized, self._refill_below, self._refill_usd)
        self._remember_day(trade.closed_at, trade.net)
        fold = self._open_pieces.setdefault(trade.id, _Pieces())
        fold.add(trade)
        if full:
            del self._open_pieces[trade.id]
            bisect.insort(self._finished, fold.combined(), key=_row_key)
            if len(self._finished) > _KEEP_FINISHED:
                del self._finished[0]

    def _remember_day(self, closed_at: Any, net: Any) -> None:
        when, value = _num(closed_at), _num(net)
        if when is None or value is None:
            return
        self._day.append((when, value))
        self._day_newest = max(self._day_newest, when)
        edge = self._day_newest - _DAY_WINDOW_S
        while self._day and self._day[0][0] < edge:
            self._day.popleft()
