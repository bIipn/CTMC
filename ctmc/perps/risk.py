"""Risk for the perps paper desk (docs/PERPS_SPEC.md 6.8, revision 2.1).

Where an isolated position is liquidated, how far a stop must sit from the price, what an open position
can still lose, how one book sizes a setup (plan_trade) and the portfolio checks a book runs before every
entry (RiskGate). Sizing and the gate are where a paper desk could flatter its owner, so every number
here carries the modelled costs, every refusal is a Reject with a plain sentence (it is shown in
Telegram), and anything unknown (a price, a spread, the day's result) is never read as zero risk.

Pure code: no clock and no I/O, `now` is always passed in. A contract error (an unknown side, stop basis
or size_mode, an impossible liquidation input) raises ValueError because it is a bug in the caller; a
market reason to stay out is a Reject.

The local day and the streak pause use the book's time zone through zoneinfo, so the status line names
PST or PDT as the clock in Los Angeles reads on that date (the spec's example writes "PT").
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

from ctmc.perps.config import cost_floor, cost_frac   # re-exported: one definition (spec 6.8)
from ctmc.perps.models import (SCRATCH_R, SIDES, STOP_BASES, PendingOrder, Plan, Position, Reject, Setup,
                               sign)

__all__ = ["RiskGate", "cost_floor", "cost_frac", "liquidation_price", "open_risk", "plan_trade",
           "stop_floor", "widen_stop"]

SIZE_MODES: tuple[str, ...] = ("fixed", "fit_leverage", "fit_margin")
COOLDOWN_LOSS_R = -0.25          # a loss this deep or deeper starts the cooldown (spec 6.8, gate step 5)
_EPS_USD = 1e-9                  # float noise in a sum of dollars never turns an exact limit into a refusal
_RECENT_MIN, _RECENT_MAX = 50, 1000   # past positions the gate reads: a bounded batch, never all history
_WIDEN_STEPS = 64                # float steps widen_stop may take to land on or beyond the floor
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")   # fixed English, whatever the host locale


# --------------------------------------------------------------------------------------------- #
# small helpers

def _finite(x) -> bool:
    """A real, finite number. bool is not a number here, and None or text is not either. An int too large
    for a float (json.loads keeps long digit runs as int) is unusable too: math.isfinite would raise."""
    if not isinstance(x, (int, float)) or isinstance(x, bool):
        return False
    try:
        return math.isfinite(x)
    except OverflowError:
        return False


def _positive(x) -> bool:
    return _finite(x) and x > 0


def _spread(spread_frac) -> float | None:
    """A spread comes from the network: a finite fraction >= 0 is known, anything else is unknown (None),
    which counts as no spread, as cost_frac does with `spread or 0`."""
    return float(spread_frac) if _finite(spread_frac) and spread_frac >= 0 else None


def _pair(value: float, other: float, places: int = 2) -> tuple[str, str]:
    """Two numbers with the same decimals, enough (up to places + 4) that they do not read the same:
    a reason never says "$15.00 is over the $15.00 cap"."""
    for p in range(places, places + 5):
        a, b = f"{value:,.{p}f}", f"{other:,.{p}f}"
        if a != b:
            break
    return a, b


def _usd(number: str) -> str:
    """'-38.20' -> '-$38.20': the sign goes before the dollar."""
    return f"-${number[1:]}" if number.startswith("-") else f"${number}"


def _money(x: float) -> str:
    return _usd(f"{x:,.2f}") if _finite(x) else "an unknown amount"


def _signed_money(x: float) -> str:
    """-$38.20, +$5.00 or $0.00: a day's result reads with its sign."""
    if abs(x) < 0.005:
        return "$0.00"
    return _money(x) if x < 0 else f"+{_money(x)}"


def _short_money(x: float) -> str:
    """$15 for whole dollars, $12.50 otherwise: limits read the way the settings write them."""
    return f"${x:,.0f}" if float(x).is_integer() else _money(x)


def _pct(frac: float) -> str:
    return f"{frac * 100:.2f}%"


def _x(leverage: float) -> str:
    return f"{leverage:g}x"


def _price_places(price: float) -> int:
    return 2 if price >= 100 else 4 if price >= 1 else 6


def _way(buffer: float) -> str:
    """How far toward liquidation a stop may sit, in words: liq_buffer 2 is "half way"."""
    words = {2: "half way", 3: "a third of the way", 4: "a quarter of the way"}
    return words.get(buffer, f"{100 / buffer:.0f}% of the way")


def _ago(seconds: float) -> str:
    return "under a minute ago" if seconds < 60 else f"{int(seconds // 60)} min ago"


# --------------------------------------------------------------------------------------------- #
# liquidation, stop floor, open risk

def liquidation_price(side: str, entry: float, leverage: float, mmr: float,
                      margin: float | None = None, qty: float | None = None) -> float:
    """Isolated-margin liquidation price with fees ignored (spec 6.8). The leverage form is the price at
    the open; the margin form uses the margin the position holds now, so funding paid moves liquidation
    closer and funding received moves it away. Needs L >= 1 and 0 < mmr < 1/L. A long whose margin
    covers the whole notional is never liquidated: its price is 0.0."""
    s = sign(side)
    if not _positive(entry):
        raise ValueError(f"entry must be a positive number, got {entry!r}")
    if not _finite(leverage) or leverage < 1:
        raise ValueError(f"leverage must be 1 or more, got {leverage!r}")
    if not _finite(mmr) or not 0 < mmr < 1 / leverage:
        raise ValueError(f"maintenance margin must be above 0 and below 1/leverage, got {mmr!r}")
    if (margin is None) != (qty is None):
        raise ValueError("margin and qty come together: give both or neither")
    if margin is None:
        liq = entry * (1 - s / leverage) / (1 - s * mmr)
    else:
        if not _positive(qty) or not _finite(margin):
            raise ValueError(f"qty must be positive and margin finite, got qty={qty!r} margin={margin!r}")
        liq = (entry - s * margin / qty) / (1 - s * mmr)
    return max(0.0, liq)


def stop_floor(entry: float, atr_15m: float | None, basis: str, strategy_cfg: dict, risk_cfg: dict,
               costs: dict, spread_frac: float | None = None) -> float | None:
    """The tightest stop distance a setup may have, in price units (spec 6.7 and 6.8): wide enough for
    the noise (min_stop_pct, and stop_min_atr x ATR(15m) on the 15m basis) and for the costs (the cost
    floor at the book's max_cost_share and the spread when known). None when it cannot be known: no
    usable entry, or no ATR(15m) on the 15m basis. The other bases need no ATR(15m): a 5m stop rests
    on decision bars, and a 4h or 1h stop (the long-hold kinds) is already a multiple of that
    timeframe's ATR. The settings are the caller's own sections."""
    if basis not in STOP_BASES:
        raise ValueError(f"unknown stop basis {basis!r}")
    if not _positive(entry):
        return None
    cost_part = cost_floor(costs, risk_cfg["max_cost_share"], _spread(spread_frac))
    min_pct = risk_cfg["min_stop_pct"]
    if basis != "15m":
        return max(min_pct, cost_part) * entry
    if not _finite(atr_15m) or atr_15m < 0:
        return None
    return max(min_pct * entry, strategy_cfg["stop_min_atr"] * atr_15m, cost_part * entry)


def widen_stop(side: str, ref: float, stop: float | None, atr_15m: float | None, basis: str,
               strategy_cfg: dict, risk_cfg: dict, costs: dict,
               spread_frac: float | None = None) -> float | None:
    """A stop tighter than stop_floor moved out to the floor, never in (spec 6.8, revision 2.1): a stop
    too tight for the fees is made wider instead of the setup being thrown away, and plan_trade then
    shrinks the size to keep the loss inside the cap. None when the stop or the floor is unknown. A stop
    on the wrong side of ref (or at it) comes back unchanged, for plan_trade to refuse with its reason."""
    s = sign(side)
    floor = stop_floor(ref, atr_15m, basis, strategy_cfg, risk_cfg, costs, spread_frac)
    if not _finite(stop) or floor is None:
        return None
    if s * (ref - stop) <= 0 or s * (ref - stop) >= floor:
        return stop
    out = ref - s * floor
    for _ in range(_WIDEN_STEPS):        # rounding must never leave the stop short of the floor
        if s * (ref - out) >= floor:
            break
        out = math.nextafter(out, -s * math.inf)
    return out


def open_risk(pos: Position, costs: dict) -> float:
    """What the position still loses, net, if its current stop fills now (spec 6.8): the price loss to
    the slipped stop, the exit fee and the open qty's unallocated entry fee and funding. A position
    riding beyond its costs has open risk 0. Unusable numbers count as unlimited risk (inf), so no check
    ever reads a broken position as safe: not finite, an entry or stop at or below zero (the formula
    alone reads a short with a zero stop as risk 0) or a negative qty."""
    s = sign(pos.side)
    if not all(_finite(v) for v in (pos.entry, pos.qty, pos.stop, pos.fees_paid, pos.funding_paid)):
        return math.inf
    if pos.entry <= 0 or pos.stop <= 0 or pos.qty < 0:
        return math.inf
    stop_fill = pos.stop * (1 - s * costs["stop_slippage_bps"] / 1e4)
    risk = (pos.qty * s * (pos.entry - stop_fill) + pos.qty * stop_fill * costs["taker_fee"]
            + pos.fees_paid + pos.funding_paid)
    return max(0.0, risk) if math.isfinite(risk) else math.inf


# --------------------------------------------------------------------------------------------- #
# plan_trade

def _cap(score, risk_cfg: dict) -> float | Reject:
    """Step 2: the planned-loss cap. With risk_by_score bands, the highest band whose minimum score the
    setup reaches; an unknown score buys no risk."""
    bands = sorted(risk_cfg.get("risk_by_score") or (), key=lambda band: band[0])
    if not bands:
        return float(risk_cfg["max_loss_usd"])
    lowest = bands[0][0]
    if not _finite(score):
        return Reject("band", f"score below the lowest risk band: the score is unknown and the lowest "
                              f"band starts at {lowest:g}")
    reached = [cap for low, cap in bands if low <= score]
    if not reached:
        a, b = _pair(score, lowest, 0)
        return Reject("band", f"score below the lowest risk band ({a} < {b})")
    return float(reached[-1])


def _rungs(mode: str, risk_cfg: dict, max_leverage: float) -> list | Reject:
    """Step 3: the leverage candidates. A fixed leverage over the symbol's maximum is refused, never
    clamped; the ladder skips the rungs above it."""
    if mode == "fit_leverage":
        ladder = sorted(risk_cfg["leverage_ladder"], reverse=True)
        rungs = [lev for lev in ladder if lev <= max_leverage]
        if not rungs:
            names = ", ".join(_x(lev) for lev in ladder)
            return Reject("leverage", f"every rung of the leverage ladder ({names}) is over the "
                                      f"{_x(max_leverage)} limit")
        return rungs
    lev = risk_cfg["leverage"]
    if lev > max_leverage:
        return Reject("leverage", f"{_x(lev)} is over the {_x(max_leverage)} limit")
    return [lev]


def plan_trade(setup: Setup, risk_cfg: dict, costs: dict, mmr: float, max_leverage: float, *,
               basis: str = "15m", spread_frac: float | None = None, price: float | None = None,
               stop: float | None = None, in_event: bool = False, maker_entry: bool = False) -> Plan | Reject:
    """Size one setup under one book's risk settings, spec 6.8 steps 1-6 in order.

    `price` overrides setup.entry as the reference and `stop` overrides setup.stops[basis]: the Book
    plans with a widened stop and re-plans at the actual fill. The first leverage rung that passes is the
    plan; when none passes, the last rung's failure is the reason. The cost guard does not depend on the
    leverage, so it refuses at once. Nothing is ever clamped to make a trade fit."""
    if basis not in STOP_BASES:
        raise ValueError(f"unknown stop basis {basis!r}")
    s = sign(setup.side)
    mode = risk_cfg["size_mode"]
    if mode not in SIZE_MODES:
        raise ValueError(f"unknown size_mode {mode!r}")
    if not _finite(max_leverage) or max_leverage < 1:
        raise ValueError(f"max_leverage must be 1 or more, got {max_leverage!r}")

    # 1. the stop for this basis
    stop = (setup.stops or {}).get(basis) if stop is None else stop
    if stop is None:
        return Reject("stop", f"no stop for this basis ({basis})")
    if not _positive(stop):
        return Reject("stop", "the stop price is not a usable number")
    # 2. the cap and 3. the leverage candidates
    cap = _cap(setup.score, risk_cfg)
    if isinstance(cap, Reject):
        return cap
    rungs = _rungs(mode, risk_cfg, max_leverage)
    if isinstance(rungs, Reject):
        return rungs

    # 4. the fill and the stop checks that no rung changes
    ref = setup.entry if price is None else price
    if not _positive(ref):
        return Reject("price_unknown", "price unknown: there is no usable price to size the trade from")
    spread = None if maker_entry else _spread(spread_frac)
    slip = 0.0 if maker_entry else costs["entry_slippage_bps"] / 1e4 + (spread / 2 if spread is not None else 0.0)
    fill = ref * (1 + s * slip)
    if not _positive(fill):
        return Reject("price_unknown", "the modelled entry price is not usable: the spread looks broken")
    if s * (fill - stop) <= 0:
        where = "below" if s > 0 else "above"
        a, b = _pair(stop, fill, _price_places(min(stop, fill)))
        return Reject("stop", f"stop {a} is not {where} the entry {b}: a {setup.side}'s stop must sit {where} it")
    dist = abs(fill - stop) / fill
    min_pct = risk_cfg["min_stop_pct"]
    if dist < min_pct:
        a, b = _pair(dist * 100, min_pct * 100)
        return Reject("stop", f"stop {a}% from the entry is tighter than the {b}% minimum")

    taker = costs["taker_fee"]
    entry_fee = costs["maker_fee"] if maker_entry else taker
    mult = costs["event_slip_mult"] if in_event else 1.0
    stop_fill = stop * (1 - s * costs["stop_slippage_bps"] / 1e4 * mult)
    margin = risk_cfg["margin_usd"]
    min_notional = risk_cfg["min_notional_usd"]
    buffer = risk_cfg["liq_buffer"]
    max_share = risk_cfg["max_cost_share"]
    cost_r: float | None = None
    last: Reject | None = None
    for lev in rungs:
        notional = margin * lev
        qty = notional / fill
        fees_est = notional * entry_fee + qty * stop_fill * taker
        planned = qty * s * (fill - stop_fill) + fees_est
        cost_usd = fees_est + qty * abs(stop - stop_fill) + qty * abs(fill - ref)
        if cost_r is None:               # costs and loss both scale with the size: one value for every rung
            cost_r = cost_usd / planned
            if cost_r > max_share:
                share, _ = _pair(cost_r * 100, max_share * 100, 0)
                return Reject("cost", f"fees and slippage are {share}% of the risk: stop too tight for the costs")
        liq = liquidation_price(setup.side, fill, lev, mmr)
        if not (s * (stop - liq) > 0 and abs(fill - stop) <= abs(fill - liq) / buffer):
            last = Reject("stop", f"stop beyond {_way(buffer)} to liquidation: the stop is {_pct(dist)} from "
                                  f"the entry and liquidation {_pct(abs(fill - liq) / fill)} at {_x(lev)}")
            continue
        if mode != "fit_margin" and planned > cap:          # fit_margin sizes down to the cap in step 6
            if mode == "fit_leverage":
                last = Reject("loss_cap", f"stop too wide for a {_short_money(cap)} loss even at {_x(lev)}")
            else:
                a, b = _pair(planned, cap)
                last = Reject("loss_cap", f"planned loss {_usd(a)} is over the {_usd(b)} cap")
            continue
        if notional < min_notional:
            a, b = _pair(notional, min_notional)
            last = Reject("notional", f"notional {_usd(a)} is under the {_usd(b)} minimum")
            continue
        used_margin = margin
        if mode == "fit_margin" and planned > cap:          # 6. same leverage, smaller size
            k = cap / planned
            notional, qty, fees_est, cost_usd = notional * k, qty * k, fees_est * k, cost_usd * k
            used_margin = margin * k
            planned = min(planned * k, cap)
            if notional < min_notional:
                a, b = _pair(notional, min_notional)
                return Reject("notional", f"notional {_usd(a)} is under the {_usd(b)} minimum after sizing "
                                          f"down to the {_money(cap)} loss cap")
        return Plan(symbol=setup.symbol, side=setup.side, leverage=float(lev), margin=float(used_margin),
                    notional=notional, qty=qty, fill=fill, stop=float(stop), stop_fill=stop_fill, liq_price=liq,
                    fees_est=fees_est, planned_loss=planned, r_dist=abs(fill - stop), cost_usd=cost_usd,
                    cost_r=cost_r, cap=float(cap), basis=basis, maker=bool(maker_entry))
    return last


# --------------------------------------------------------------------------------------------- #
# the portfolio gate

def _entries(pending: Mapping[str, PendingOrder] | None) -> list[tuple[str, PendingOrder]]:
    """The book's queued entries as (symbol, order). The Book passes entries only; a close is filtered
    out here anyway, because a close never takes a slot or adds risk."""
    out = []
    for key, po in (pending or {}).items():
        if po is not None and getattr(po, "kind", None) == "entry":
            out.append((getattr(po, "symbol", "") or key, po))
    return out


def _pending_side(po: PendingOrder) -> str | None:
    """The side of a queued entry; None when neither its setup nor its plan says (counts as same side)."""
    for source in (po.setup, po.plan):
        side = getattr(source, "side", None)
        if side in SIDES:
            return side
    return None


def _r(row) -> float | None:
    r = getattr(row, "r_multiple", None)
    return float(r) if _finite(r) else None


def _outcome(row) -> str:
    """win | loss | scratch, as ClosedTrade.outcome: |R| <= SCRATCH_R is a scratch, and the net decides
    when R is unknown."""
    r = _r(row)
    if r is None:
        net = getattr(row, "net", None)
        if not _finite(net) or net == 0:
            return "scratch"
        return "win" if net > 0 else "loss"
    if abs(r) <= SCRATCH_R:
        return "scratch"
    return "win" if r > 0 else "loss"


def _cooldown_loss(row) -> bool:
    """A loss that starts the cooldown: R at or below -0.25 (a scratch never counts); a losing net when R
    is unknown."""
    r = _r(row)
    if r is None:
        net = getattr(row, "net", None)
        return _finite(net) and net < 0
    return r <= COOLDOWN_LOSS_R


class RiskGate:
    """The portfolio checks one book runs before every entry (spec 6.8), in the spec's order, and the
    desk's one-line status of blocks that stop every entry.

    It reads the broker through four members only (positions, open_risk, day_net, recent_positions) and
    changes nothing it is given. Unknown numbers fail closed: an unknown day's result or open risk refuses
    the entry, and a pending entry without a plan counts at the largest cap the book can use."""

    def __init__(self, risk_cfg: dict, tz: str):
        if not isinstance(tz, str) or not tz:
            raise ValueError(f"unknown time zone {tz!r}")
        try:
            self._zone = ZoneInfo(tz)
        except (KeyError, ValueError, OSError) as exc:      # ZoneInfoNotFoundError is a KeyError
            raise ValueError(f"unknown time zone {tz!r}") from exc
        self._tz = tz
        self._max_open = int(risk_cfg["max_open_positions"])
        self._max_same = int(risk_cfg["max_same_direction"])
        self._cluster = float(risk_cfg["cluster_risk_usd"])
        self._daily = float(risk_cfg["daily_loss_usd"])
        self._cooldown_min = risk_cfg["cooldown_after_loss_min"]
        self._cooldown_s = float(self._cooldown_min) * 60.0
        streak_n, streak_min = risk_cfg["losing_streak_pause"]
        self._streak_n, self._streak_s = int(streak_n), float(streak_min) * 60.0
        caps = [risk_cfg["max_loss_usd"]] + [cap for _, cap in risk_cfg.get("risk_by_score") or ()]
        self._worst_cap = float(max(caps))
        self._recent_n = min(_RECENT_MAX, max(_RECENT_MIN, 4 * self._streak_n))

    def allow(self, broker, setup: Setup, plan: Plan, now: float,
              pending: Mapping[str, PendingOrder]) -> Reject | None:
        """None when the entry may go ahead, else the first check that refuses it, in the spec's order:
        symbol_open, max_open, same_direction, cluster, daily_loss, cooldown, streak. `pending` holds this
        book's queued entries, which count as open. Free margin is the broker's check."""
        side, symbol = setup.side, setup.symbol
        sign(side)
        if not _finite(now):
            raise ValueError(f"now must be a finite timestamp, got {now!r}")
        entries = _entries(pending)
        held = {getattr(pos, "symbol", "") or key: pos.side for key, pos in broker.positions.items()}
        # 1. one position or pending entry per symbol
        if symbol in held:
            return Reject("symbol_open", f"{symbol} already has an open position")
        if any(sym == symbol for sym, _ in entries):
            return Reject("symbol_open", f"{symbol} already has an entry waiting to fill")
        # 2. slots, over open plus pending
        sides = dict(held)
        for sym, po in entries:
            sides.setdefault(sym, _pending_side(po))
        if len(sides) >= self._max_open:
            return Reject("max_open", f"{len(sides)} positions open or waiting to fill: the limit is "
                                      f"{self._max_open}")
        same = sum(1 for other in sides.values() if other in (side, None))
        if same >= self._max_same:
            return Reject("same_direction", f"{same} {side}{'s' if same != 1 else ''} open or waiting to "
                                            f"fill: the limit is {self._max_same}")
        # 3. cluster risk in this direction
        pending_same = sum(self._pending_loss(po) for _, po in entries if _pending_side(po) in (side, None))
        cluster = broker.open_risk(side=side) + pending_same + plan.planned_loss
        if not _finite(cluster):
            return Reject("cluster", f"the risk already on {side}s cannot be worked out: no new {side} entries")
        if cluster > self._cluster + _EPS_USD:
            a, b = _pair(cluster, self._cluster)
            return Reject("cluster", f"{side}s would have {_usd(a)} at risk together, over the {_usd(b)} limit")
        # 4. the day's realized result with everything still at risk
        day_net = broker.day_net(now, self._tz)
        at_risk = broker.open_risk() + sum(self._pending_loss(po) for _, po in entries)
        if not (_finite(day_net) and _finite(at_risk) and _finite(plan.planned_loss)):
            return Reject("daily_loss", "today's result or the open risk is unknown: no new entries until "
                                        "it is known")
        if day_net - at_risk - plan.planned_loss < -self._daily - _EPS_USD:
            return Reject("daily_loss", f"daily loss limit: {_signed_money(day_net)} realized today and "
                                        f"{_money(at_risk)} at risk, so a {_money(plan.planned_loss)} loss "
                                        f"could take the day past -{_short_money(self._daily)}")
        rows = self._recent(broker)
        # 5. cooldown after a loss on this symbol and side (a re-entry has its own limits: Book.reentry)
        refused = None if setup.kind == "reentry" else self._cooldown(rows, symbol, side, now)
        if refused is not None:
            return refused
        # 6. losing streak
        until = self._streak_until(rows, now)
        if until is not None:
            return Reject("streak", self._streak_text(until, now))
        return None

    def status(self, broker, now: float) -> str:
        """One plain line for the desk about a block that stops every new entry, "" when none: the
        losing-streak pause first, else the daily loss limit. Per-symbol blocks (a symbol open, a
        cooldown) are not listed."""
        if not _finite(now):
            raise ValueError(f"now must be a finite timestamp, got {now!r}")
        until = self._streak_until(self._recent(broker), now)
        if until is not None:
            return self._streak_text(until, now)
        day_net = broker.day_net(now, self._tz)
        at_risk = broker.open_risk()
        if not (_finite(day_net) and _finite(at_risk)):
            return "new entries paused: today's result or the open risk is unknown"
        if day_net - at_risk <= -self._daily + _EPS_USD:
            return (f"daily loss limit: {_signed_money(day_net)} realized, {_money(at_risk)} at risk of "
                    f"{_short_money(self._daily)}")
        return ""

    # ---- helpers ---------------------------------------------------------------------------- #

    def _pending_loss(self, po: PendingOrder) -> float:
        """A queued entry's planned loss; without a usable plan, the largest cap this book can use."""
        loss = getattr(po.plan, "planned_loss", None)
        return float(loss) if _finite(loss) and loss >= 0 else self._worst_cap

    def _recent(self, broker) -> list:
        """The book's last finished positions (combined rows), newest first, read in one bounded batch.
        Sorted by close time with the broker's own order kept for ties."""
        rows = [row for row in broker.recent_positions(self._recent_n)
                if _finite(getattr(row, "closed_at", None))]
        rows.sort(key=lambda row: row.closed_at)
        rows.reverse()
        return rows

    def _cooldown(self, rows: list, symbol: str, side: str, now: float) -> Reject | None:
        if self._cooldown_s <= 0:
            return None
        for row in rows:                                     # newest first
            age = now - row.closed_at
            if age >= self._cooldown_s:
                break
            if getattr(row, "symbol", None) != symbol or getattr(row, "side", None) != side:
                continue
            if not _cooldown_loss(row):
                continue
            r = _r(row)
            lost = f"{r:.2f}R" if r is not None else _money(row.net)
            return Reject("cooldown", f"{symbol} {side} closed at a loss ({lost}) {_ago(age)}: wait "
                                      f"{self._cooldown_min:g} min after a loss before trading it again")
        return None

    def _streak_until(self, rows: list, now: float) -> float | None:
        """When the losing-streak pause ends, or None: the last N finished positions, scratches
        skipped, were all losses and the latest of them closed less than the pause ago."""
        n = self._streak_n
        if n <= 0 or self._streak_s <= 0:
            return None
        losses = []
        for row in rows:                                     # newest first
            outcome = _outcome(row)
            if outcome == "scratch":
                continue
            if outcome != "loss":
                return None
            losses.append(row)
            if len(losses) == n:
                break
        if len(losses) < n or now - losses[0].closed_at >= self._streak_s:
            return None
        return losses[0].closed_at + self._streak_s

    def _streak_text(self, until: float, now: float) -> str:
        """'paused after 3 losses in a row until 14:30 PDT', with the weekday when the pause ends on
        another local day. The minute is rounded up, so the line never names a time before the end."""
        local = datetime.fromtimestamp(math.ceil(until / 60.0) * 60.0, self._zone)
        clock = f"{local.hour:02d}:{local.minute:02d} {local.tzname()}"
        if local.date() != datetime.fromtimestamp(now, self._zone).date():
            clock = f"{_WEEKDAYS[local.weekday()]} {clock}"
        lead = "paused after a loss" if self._streak_n == 1 else f"paused after {self._streak_n} losses in a row"
        return f"{lead} until {clock}"
