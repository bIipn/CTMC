"""Plain-English explanations of every paper decision (docs/PERPS_SPEC.md 6.22).

The owner asked that everything the desk does, good or bad, be "descriptively said why and how it came to
the conclusion", so each paper decision is also a lesson. This module turns the objects the books already
return into text: an entry (the enter Decision with its plan, and the opened Position), an exit or a
partial (a ClosedTrade, read beside the Position it closed), a skipped setup (every book's skip Decision
for one setup), a waiting order that expired or was cancelled, and an hourly roll-up of skip counts.

Each explanation is a `Note` with a short text (Telegram, a few lines), a full text (markdown for the
journal file) and a JSON-safe `data` row (the journal's JSONL twin). Pure code: no clock, no I/O, no
network, no randomness and no AI call. Every "what this teaches" line is a fixed template filled from the
trade's own numbers, so the same trade always reads the same; nothing is claimed that the data does not
show, and one trade is never called proof of anything.

Values the objects do not carry are worked out from the plan and the book's settings, never guessed: the
leverage rung's reason replays the ladder of risk.plan_trade (step 4) with the plan's own fill, stop and
cap, and says so when the replay does not land on the plan's leverage; liquidation distances come from the
plan and the position. Unknown values print "n/a", never 0.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from ctmc.perps.config import cost_floor
from ctmc.perps.models import FILTER_BLOCKERS, SWING_TFS, ClosedTrade, Decision, Plan, Position, sign
from ctmc.perps.risk import liquidation_price

__all__ = ["GLOSS_R", "CODE_MEANINGS", "EXIT_MEANINGS", "EntryInfo", "Note", "explain_entry", "explain_exit",
           "explain_partial", "explain_skips", "explain_order_end", "explain_rollup", "ladder_steps",
           "lessons", "telegram_cut", "TEACH_CAVEAT"]

GLOSS_R = "R is the planned loss of the trade (fees and slippage included); -1R means the full planned loss."
TEACH_CAVEAT = "One trade proves nothing; see the book's record after 100 trades."
TELEGRAM_EXPLAIN_MAX = 1500          # characters of explanation under a trade alert (Telegram allows 4096)
FAST_STOP_MIN = 30                   # a stop hit within this many minutes is a fast failure
STOP_PATH_MAX = 6                    # stop moves listed in an exit's path (the newest)

# What each skip code means, in plain words (SKIP_CODES): the decision's own sentence gives the values.
CODE_MEANINGS: dict[str, str] = {
    "price_unknown": "there was no usable price to plan from",
    "stale": "a data feed was too old to trust",
    "not_ready": "not enough history yet for an indicator the setup needs",
    "coverage": "too few higher timeframes were known to judge the trend",
    "room_unknown": "not enough history to find the levels ahead",
    "event": "a high-impact economic release window was open or about to open",
    "cascade": "a liquidation cascade was running, or the guard could not see one",
    "security": "a hack, exploit or depeg headline was out for the coin",
    "no_stop": "no stop could be placed",
    "bias": "the trade went against the higher-timeframe trend",
    "leader": "the coin this one follows was moving hard the other way",
    "structure": "the 15m structure did not agree with the side",
    "daily": "the daily trend pointed the other way",
    "regime": "the market regime does not suit this kind of setup",
    "extension": "the price had already run too far from the 24h VWAP",
    "chase": "the entry would have been too far past the level (a chase)",
    "funding": "funding was crowded on this side",
    "room": "not enough room to the next level for the risk taken",
    "kind": "this book does not trade this kind of setup",
    "score": "the setup scored below this book's minimum",
    "confirm": "taker flow or participation did not confirm",
    "volume": "volume was below this book's minimum",
    "hours": "outside this book's trading hours",
    "guide": "the book this one follows held no trade on that side of the coin",
    "stop": "the stop could not be placed or was too tight",
    "band": "the score was below the lowest risk band",
    "leverage": "no allowed leverage fits",
    "cost": "fees and slippage would be too large a share of the risk",
    "loss_cap": "the stop is too wide for the planned-loss cap even at the lowest leverage",
    "notional": "the position would be under the minimum size",
    "symbol_open": "this book already holds or waits on this coin",
    "max_open": "this book already holds its maximum number of positions",
    "same_direction": "too many positions in the same direction already",
    "cluster": "the risk already on this side is at its limit",
    "daily_loss": "today's loss plus the open risk would pass the daily limit",
    "cooldown": "a loss on this coin and side happened recently (cooldown)",
    "streak": "the book is paused after a losing streak",
    "margin": "not enough free margin in the paper account",
    "used": "this book already acted on this level",
    "moved": "the price moved away before the entry could fill",
    "expired": "the waiting entry ran out of time",
    "shutdown": "the desk stopped before the order filled",
    "replayed": "the decision bar was too old to trade on",
}

EXIT_MEANINGS: dict[str, str] = {
    "stop_initial": "the first protective stop was hit",
    "stop_breakeven": "the breakeven stop (entry plus costs) was hit",
    "stop_trail": "the trailing stop was hit",
    "take_profit": "the profit target filled in full",
    "partial": "part of the position was taken at the partial target",
    "time": "the time limit ran out",
    "trend_flip": "the stop tightened after the trend turned was hit",
    "event": "it was flattened before a high-impact release",
    "liquidation": "the price reached the liquidation price",
    "manual": "it was closed by hand",
    "risk_off": "a protection closed it (a data gap that could not be checked)",
    "end_of_data": "the backtest ended with it open",
}

_LEVEL_WORDS = {"prior_day_high": "yesterday's high", "prior_day_low": "yesterday's low",
                "asia_high": "the Asia high", "asia_low": "the Asia low", "pivot_1h": "the 1h pivot",
                "pivot_4h": "the 4h level", "swing_15m_low": "the 15m swing low",
                "swing_15m_high": "the 15m swing high", "swing_5m_low": "the 5m swing low",
                "swing_5m_high": "the 5m swing high", "prior_week_high": "last week's high",
                "prior_week_low": "last week's low", "week_open": "the week open", "month_open": "the month open",
                "recent_high": "the recent high", "recent_low": "the recent low", "donchian": "the range edge",
                "donchian_4h": "the 4h range edge", "donchian_1h": "the 1h range edge",
                "pullback": "the pullback extreme"}
_COMPONENTS = ("trend", "setup", "flow", "participation", "positioning", "context")
_KIND_WORDS = {"breakout": "breakout", "pullback": "pullback", "reclaim": "reclaim", "donchian": "Donchian breakout",
               "reentry": "re-entry", **{kind: f"{tf} breakout" for kind, tf in SWING_TFS.items()}}
_TF_WORDS = {"4h": "four-hour", "1h": "one-hour"}        # the bars of a long-hold kind, spelled out
_SHORT_RUNGS = 3          # the short text lists every leverage rung up to this many
_REGIME_WORDS = {"trend": "trending", "range": "ranging", "chop": "choppy", "unknown": "of unknown regime"}


@dataclass
class Note:
    """One explained journal entry: short (Telegram), full (markdown) and data (JSONL)."""
    kind: str                 # entry | exit | partial | skips | order | rollup | notice
    ts: float
    book: str
    symbol: str
    short: str
    full: str
    data: dict = field(default_factory=dict)


# --------------------------------------------------------------------------------------------- #
# number words

def _f(x) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        return float(x) if math.isfinite(x) else None
    except OverflowError:
        return None


def _px(x) -> str:
    v = _f(x)
    if v is None:
        return "n/a"
    a = abs(v)
    places = 0 if a >= 10000 else 2 if a >= 100 else 3 if a >= 1 else 6
    return f"{v:,.{places}f}"


def _usd(x, signed: bool = False) -> str:
    v = _f(x)
    if v is None:
        return "n/a"
    if abs(v) < 0.005:
        return "$0.00"
    text = f"${abs(v):,.2f}"
    if v < 0:
        return "-" + text
    return ("+" + text) if signed else text


def _r(x) -> str:
    v = _f(x)
    return "n/a" if v is None else f"{v:+.2f}R"


def _pct(frac, places: int = 2) -> str:
    v = _f(frac)
    return "n/a" if v is None else f"{v * 100:.{places}f}%"


def _x(lev) -> str:
    v = _f(lev)
    return "n/a" if v is None else f"{v:g}x"


def _dur(seconds) -> str:
    v = _f(seconds)
    if v is None or v < 0:
        return "n/a"
    if v < 1:
        return "under a second"
    if v < 60:
        return f"{int(v)} s"
    m = int(round(v / 60.0))
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d{h}h"


def _zone(tz: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(tz or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def stamp(ts, tz: str | None, *, day: bool = False) -> str:
    """13:50 PST, or with day=True Fri Dec 18 13:50 PST (the desk's date style)."""
    v = _f(ts)
    if v is None:
        return "n/a"
    try:
        dt = datetime.fromtimestamp(v, _zone(tz))
    except (OverflowError, OSError, ValueError):
        return "n/a"
    if day:
        return f"{dt:%a %b} {dt.day} {dt:%H:%M %Z}"
    return f"{dt:%H:%M %Z}"


def _plain(text, limit: int = 240) -> str:
    """Text that came with an object (a reason, a blocker sentence): one line, control characters out."""
    if not isinstance(text, str):
        return ""
    out = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return out if len(out) <= limit else out[: limit - 1] + "\u2026"


def _side_word(side, up: str, down: str) -> str:
    return up if side == "long" else down


def _level_name(kind) -> str:
    if not isinstance(kind, str) or not kind:
        return "the level"
    return _LEVEL_WORDS.get(kind, kind.replace("_", " "))


def _num_map(x) -> dict:
    return x if isinstance(x, Mapping) else {}


def _json(x, depth: int = 0):
    """A JSON-safe copy: finite numbers rounded, other values as text, bounded depth."""
    if x is None or isinstance(x, (bool, str)):
        return x[:500] if isinstance(x, str) else x
    if isinstance(x, (int, float)):
        v = _f(x)
        return None if v is None else (int(v) if isinstance(x, int) else round(v, 8))
    if depth > 3:
        return None
    if isinstance(x, Mapping):
        return {str(k)[:64]: _json(v, depth + 1) for k, v in list(x.items())[:64]}
    if isinstance(x, (list, tuple)):
        return [_json(v, depth + 1) for v in list(x)[:64]]
    return str(x)[:200]


def telegram_cut(text: str, limit: int = TELEGRAM_EXPLAIN_MAX) -> str:
    """The explanation under a trade alert, at most `limit` characters (cut at a line where it can)."""
    text = text or ""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    nl = cut.rfind("\n")
    if nl > limit // 2:
        cut = cut[:nl]
    return cut.rstrip() + "\u2026"


# --------------------------------------------------------------------------------------------- #
# the leverage ladder, replayed

def ladder_steps(plan: Plan, side: str, symbol: str, risk_cfg: Mapping, costs: Mapping,
                 mmr: float | None, max_leverage: float | None) -> tuple[list[str], bool]:
    """Why the plan's leverage, rung by rung: risk.plan_trade's steps 3 and 4 replayed with the plan's own
    fill, stop, stop fill and cap. Returns (one plain line per rung, True when the replay lands on the
    plan's leverage). A fixed or fit_margin book has one rung: its own leverage."""
    rows, ok = _ladder(plan, side, symbol, risk_cfg, costs, mmr, max_leverage)
    return [long for long, _short in rows], ok


def _ladder(plan, side, symbol, risk_cfg, costs, mmr, max_leverage) -> tuple[list[tuple[str, str]], bool]:
    """(long, short) per rung, and whether the replay matched the plan."""
    mode = risk_cfg.get("size_mode")
    lev_plan = _f(getattr(plan, "leverage", None))
    if mode != "fit_leverage":
        what = "fixed" if mode == "fixed" else "fixed, sized down to the loss cap"
        text = f"{_x(lev_plan)}: this book's {what} leverage"
        return [(text, text)], True
    fill, stop, stop_fill = (_f(getattr(plan, k, None)) for k in ("fill", "stop", "stop_fill"))
    cap, mmr_v, max_v = _f(getattr(plan, "cap", None)), _f(mmr), _f(max_leverage)
    unread = f"{_x(lev_plan)}: chosen by the book's leverage ladder"
    try:
        ladder = sorted((float(x) for x in risk_cfg.get("leverage_ladder") or ()), reverse=True)
        margin = float(risk_cfg["margin_usd"])
        buffer = float(risk_cfg["liq_buffer"])
        min_notional = float(risk_cfg["min_notional_usd"])
        taker = float(costs["taker_fee"])
        entry_fee = float(costs["maker_fee"]) if getattr(plan, "maker", False) else taker
    except (KeyError, TypeError, ValueError):
        return [(unread + " (its settings could not be read)", unread)], False
    if None in (fill, stop, stop_fill, cap, mmr_v, max_v) or fill <= 0 or side not in ("long", "short"):
        return [(unread, unread)], False
    s = sign(side)
    dist = abs(fill - stop) / fill
    rows: list[tuple[str, str]] = []
    chosen = None
    for lev in ladder:
        if chosen is not None:
            break
        if lev > max_v:
            rows.append((f"{_x(lev)}: skipped, over {symbol}'s {_x(max_v)} venue limit",
                         f"{_x(lev)} over the {_x(max_v)} limit"))
            continue
        notional = margin * lev
        qty = notional / fill
        fees = notional * entry_fee + qty * stop_fill * taker
        planned = qty * s * (fill - stop_fill) + fees
        try:
            liq = liquidation_price(side, fill, lev, mmr_v)
        except ValueError:
            rows.append((f"{_x(lev)}: skipped, no liquidation price at this leverage", f"{_x(lev)} unusable"))
            continue
        liq_dist = abs(fill - liq) / fill
        if not (s * (stop - liq) > 0 and abs(fill - stop) <= abs(fill - liq) / buffer):
            rows.append((f"{_x(lev)}: skipped, the stop ({_pct(dist)} away) would sit past {_way(buffer)} to "
                         f"liquidation ({_pct(liq_dist)} away at {_x(lev)})",
                         f"{_x(lev)} puts the stop past {_way(buffer)} to liquidation"))
            continue
        if planned > cap:
            rows.append((f"{_x(lev)}: skipped, the planned loss would be {_usd(planned)}, over the {_usd(cap)} cap",
                         f"{_x(lev)} would risk {_usd(planned)}, over the {_usd(cap)} cap"))
            continue
        if notional < min_notional:
            rows.append((f"{_x(lev)}: skipped, {_usd(notional)} notional is under the {_usd(min_notional)} minimum",
                         f"{_x(lev)} under the minimum size"))
            continue
        share = abs(fill - stop) / abs(fill - liq) if fill != liq else None
        rows.append((f"{_x(lev)}: chosen, the highest rung where the planned loss ({_usd(planned)}) fits the "
                     f"{_usd(cap)} cap and the stop is {_pct(share, 0)} of the way to liquidation",
                     f"{_x(lev)} chosen"))
        chosen = lev
    ok = chosen is not None and lev_plan is not None and abs(chosen - lev_plan) < 1e-9
    if not ok:
        text = f"(the replay did not land on the plan's {_x(lev_plan)}; the plan's leverage stands)"
        rows.append((text, text))
    return rows, ok


def _way(buffer: float) -> str:
    return {2.0: "half way", 3.0: "a third of the way", 4.0: "a quarter of the way"}.get(
        float(buffer), f"{100 / buffer:.0f}% of the way")


# --------------------------------------------------------------------------------------------- #
# entries

def _stop_rule(kind: str, side: str, basis: str, strat: Mapping | None = None) -> str:
    below = _side_word(side, "below", "above")
    low = _side_word(side, "low", "high")
    extreme = _side_word(side, "lowest low", "highest high")
    if kind in SWING_TFS and basis == SWING_TFS[kind]:     # a long-hold kind's stop, the only one on its basis
        mult = _f((strat or {}).get(f"{kind}_stop_atr"))
        return f"{mult:g} ATR({basis}) {below} the price at the decision" if mult else \
            f"a multiple of ATR({basis}) {below} the price at the decision"
    if basis == "5m":
        rules = {"breakout": f"0.2 ATR {below} the {extreme} of the last 3 decision bars",
                 "donchian": f"0.2 ATR {below} the {extreme} of the last 3 decision bars",
                 "pullback": f"0.25 ATR {below} the {extreme} of the last 4 decision bars",
                 "reclaim": f"0.2 ATR {below} the sweep's extreme",
                 "reentry": f"0.2 ATR {below} the {extreme} since the stop-out"}
    else:
        rules = {"breakout": f"the tighter of half an ATR(15m) {below} the broken level and just {below} the "
                             f"latest 15m swing {low}",
                 "donchian": f"the tighter of half an ATR(15m) {below} the broken edge and just {below} the "
                             f"latest 15m swing {low}",
                 "pullback": f"a quarter ATR(15m) {below} the pullback {low}",
                 "reclaim": f"0.2 ATR(15m) {below} the sweep's extreme",
                 "reentry": f"0.2 ATR(15m) {below} the {extreme} since the stop-out"}
    return rules.get(kind, "where the setup's idea is proven wrong")


def _trigger_level(level_kind, side: str, strat: Mapping) -> str:
    """The broken level's name as the setup's own reason names it (a Donchian level is "the 4h high")."""
    if level_kind == "donchian":
        hours = _f(strat.get("breakout_lookback_h"))
        return f"the {hours:g}h {_side_word(side, 'high', 'low')}" if hours else "the range edge"
    if level_kind == "pivot_1h":
        return f"the 1h pivot {_side_word(side, 'high', 'low')}"
    for kind, tf in SWING_TFS.items():
        if level_kind == f"donchian_{tf}":
            bars = _f(strat.get(f"{kind}_lookback"))
            return (f"the {_side_word(side, 'highest high', 'lowest low')} of the "
                    f"{format(bars, 'g') + ' ' if bars else ''}{_TF_WORDS[tf]} bars before it")
    return _level_name(level_kind)


def _trigger_sentence(kind: str, side: str, level, level_kind, tf: str, strat: Mapping | None = None) -> str:
    above = _side_word(side, "above", "below")
    strat = strat or {}
    if kind == "breakout":
        return (f"The {tf} bar closed {above} {_trigger_level(level_kind, side, strat)} at {_px(level)} on a "
                f"{_side_word(side, 'rising', 'falling')} bar: a breakout {side}.")
    if kind == "pullback":
        return (f"In a {_side_word(side, 'rising', 'falling')} 15m structure the price pulled back to the 15m EMA20 "
                f"or the 24h VWAP and the {tf} bar closed back {above} the bar before it: a pullback {side}, "
                f"with the pullback extreme at {_px(level)}.")
    if kind == "reclaim":
        return (f"The price swept {_side_word(side, 'below', 'above')} {_trigger_level(level_kind, side, strat)} at {_px(level)} "
                f"and closed back {above} it, confirmed by taker flow, a liquidation spike or a rejection wick on volume: a reclaim {side}.")
    if kind == "donchian":
        return f"The {tf} bar closed {above} the edge of the recent range at {_px(level)}: a Donchian breakout {side}."
    if kind == "reentry":
        return (f"The last {side} was stopped out, and the {tf} bar closed back {above} its entry at {_px(level)} "
                f"with the trend still on its side: a re-entry {side}.")
    if kind in SWING_TFS:
        bars = SWING_TFS[kind]
        return (f"The {bars} bar closed {above} {_trigger_level(f'donchian_{bars}', side, strat)} at {_px(level)}: "
                f"a {bars} breakout {side}.")
    return f"A {kind or 'setup'} {side} triggered."


def _signals_line(feat: Mapping) -> str:
    parts = []
    bias = _f(feat.get("bias"))
    parts.append(f"bias {bias:+.2f}" if bias is not None else "bias n/a")
    regime = feat.get("regime")
    parts.append(f"regime {regime}" if isinstance(regime, str) else "regime n/a")
    ext = _f(feat.get("ext_atr"))
    parts.append(f"extension {ext:+.2f} ATR(1h) past the 24h VWAP in the trade's direction" if ext is not None
                 else "extension n/a")
    vz = _f(feat.get("volume_z"))
    parts.append(f"volume z {vz:+.2f}" if vz is not None else "volume z n/a")
    br = _f(feat.get("buy_ratio_15m"))
    parts.append(f"taker buys {br * 100:.0f}% (15m)" if br is not None else "taker flow n/a")
    oi = _f(feat.get("oi_change_1h"))
    parts.append(f"OI {oi * 100:+.2f}%/1h" if oi is not None else "OI n/a")
    fund = _f(feat.get("funding_8h"))
    parts.append(f"funding {fund * 100:+.4f}%/8h" if fund is not None else "funding n/a")
    spread = _f(feat.get("spread_frac"))
    if spread is not None:
        parts.append(f"spread {spread * 100:.3f}%")
    return ", ".join(parts)


def _score_line(score, components: Mapping, weights: Mapping) -> tuple[str, str]:
    bits = []
    for k in _COMPONENTS:
        c, w = _f(components.get(k)), _f(weights.get(k))
        if c is None or w is None:
            bits.append(f"{k} n/a")
        else:
            bits.append(f"{k} {c * w:.1f}/{w:g}")
    sc = _f(score)
    return f"score {sc:.1f}" if sc is not None else "score n/a", ", ".join(bits)


@dataclass
class EntryInfo:
    """What the journal keeps from an entry for the exit's lessons."""
    kind: str = ""
    regime: str | None = None
    score: float | None = None
    blockers: dict = field(default_factory=dict)
    ignored: list = field(default_factory=list)       # filter blocker codes this book ignored
    liq_dist: float | None = None
    stop_dist: float | None = None
    leverage: float | None = None
    target: float | None = None


def explain_entry(decision: Decision, pos: Position, vcfg: Mapping, pcfg: Mapping, *,
                  waited_s: float | None = None, retest: bool | None = None) -> tuple[Note, EntryInfo]:
    """An opened position, read with the enter Decision that planned it (its plan, signals and score)."""
    tz = pcfg.get("timezone")
    tf = pcfg.get("decision_tf", "5m")
    risk, strat, exits_cfg = (_num_map(vcfg.get(k)) for k in ("risk", "strategy", "exits"))
    costs = _num_map(pcfg.get("costs"))
    book = str(vcfg.get("name") or getattr(pos, "variant", "") or "n/a")
    sym, side = str(getattr(pos, "symbol", "") or "n/a"), getattr(pos, "side", None)
    kind = getattr(decision, "kind", None) or getattr(pos, "kind", "") or ""
    feat = _num_map(getattr(decision, "features", None))
    plan = getattr(decision, "plan", None)
    basis = getattr(plan, "basis", None) or strat.get("stop_basis", "15m")
    meta = _num_map(getattr(pos, "meta", None))
    entry, stop = _f(getattr(pos, "entry", None)), _f(getattr(pos, "initial_stop", None))
    lev = _f(getattr(pos, "leverage", None))
    liq = _f(getattr(plan, "liq_price", None)) if plan is not None else None
    if liq is None:
        liq = _f(getattr(pos, "liq_price", None))
    stop_dist = abs(entry - stop) / entry if entry and stop is not None else None
    liq_dist = abs(entry - liq) / entry if entry and liq is not None else None
    level = feat.get("level") if feat.get("level") is not None else meta.get("level")
    level_kind = feat.get("level_kind")
    target = _f(meta.get("target"))
    target_kind = feat.get("target_kind")
    room = _f(_num_map(feat.get("room_r")).get(basis))
    if entry and stop is not None and target is not None and side in ("long", "short"):
        d = abs(entry - stop)
        room = sign(side) * (target - entry) / d if d > 0 else room
    found = _f(_num_map(feat.get("stop_pct")).get(basis))
    score_word, parts = _score_line(getattr(decision, "score", None), _num_map(getattr(decision, "components", None)),
                                    _num_map(strat.get("weights")))
    blockers = _num_map(getattr(decision, "blockers", None))
    ignore = set(strat.get("ignore_blockers") or ())
    ignored = [c for c in blockers if c in FILTER_BLOCKERS and c in ignore]
    reasons = [_plain(r) for r in (getattr(decision, "reasons", None) or []) if _plain(r)]
    maker = bool(getattr(plan, "maker", False)) if plan is not None else bool(meta.get("maker"))
    retest = maker if retest is None else retest

    # the reasoning chain
    chain = [_trigger_sentence(kind, side, level, level_kind, tf, strat)]
    bias = _f(feat.get("bias"))
    bias_min = _f(strat.get("bias_min"))
    if bias is not None and side in ("long", "short"):
        with_trend = sign(side) * bias >= (bias_min or 0.0)
        lean = f"The higher timeframes lean {'up' if bias > 0 else 'down' if bias < 0 else 'nowhere'}"
        if "bias" in ignore:              # a book that waives the bias warning has no such requirement
            chain.append(f"{lean} (bias {bias:+.2f}; this book trades with or against them).")
        else:
            need = ("" if bias_min is None else
                    f"; a long needs {bias_min:+.2f} or more" if side == "long" else f"; a short needs {-bias_min:+.2f} or less")
            chain.append(f"{lean} (bias {bias:+.2f}{need}), so the {side} {'goes with' if with_trend else 'goes against'} "
                         f"the trend.")
    regime = feat.get("regime") if isinstance(feat.get("regime"), str) else None
    if regime == "unknown":
        chain.append("The market regime was unclear at the decision.")
    elif regime:
        chain.append(f"The market read as {_REGIME_WORDS.get(regime, regime)} at the decision.")
    sc, mins = _f(getattr(decision, "score", None)), _f(strat.get("min_score"))
    if mins is not None and mins <= 0:
        chain.append(f"This book takes every {_KIND_WORDS.get(kind, kind)}: the score only ranks the coins that "
                     f"signal together.")
    elif sc is not None and mins is not None:
        chain.append(f"The score {sc:.1f} cleared this book's minimum of {mins:g}.")
    min_rr = _f(strat.get("min_rr"))
    no_room_rule = min_rr is not None and min_rr <= 0
    if target is not None:
        need = ("." if min_rr is None else " (this book has no room rule)." if no_room_rule
                else f" (this book needs {min_rr:g}R).")
        chain.append(f"Room to {_level_name(target_kind) if target_kind else 'the next level'} at {_px(target)}: "
                     f"{room:.1f}R" + need
                     if room is not None else f"The next level ahead is {_px(target)}.")
    elif no_room_rule:
        chain.append("No level stands ahead within the history checked (open sky).")
    else:
        chain.append("No level stands ahead within the history checked (open sky), so the room check passed.")
    for code in ignored:
        chain.append(f"Warning this book ignores (base would refuse): {_plain(blockers.get(code), 160)}.")
    chain.append("The portfolio checks passed at the fill: open positions, same-direction count, cluster risk, "
                 "daily loss, cooldown and losing streak.")

    # the size math
    size = []
    how = ("a retest limit at the broken level, filled as maker (no slippage)" if retest
           else "a market order at the first trade after the decision, with modelled slippage")
    when = f"; it filled {_dur(waited_s)} after the decision" if waited_s is not None and waited_s >= 0 else ""
    size.append(f"Entry {_px(entry)}: {how}{when}.")
    floor_bits = []
    msp = _f(risk.get("min_stop_pct"))
    if msp is not None:
        floor_bits.append(f"{_pct(msp)} (min_stop_pct)")
    if basis == "15m":
        sma = _f(strat.get("stop_min_atr"))
        if sma is not None:
            floor_bits.append(f"{sma:g} ATR(15m)")
    try:
        cf = cost_floor(dict(costs), float(risk["max_cost_share"]), _f(feat.get("spread_frac")))
        floor_bits.append(f"{_pct(cf)} (where fees and slippage stay under {float(risk['max_cost_share']) * 100:.0f}% "
                          f"of the loss)")
    except (KeyError, TypeError, ValueError):
        pass
    stop_txt = (f"Stop {_px(stop)}, {_pct(stop_dist)} from the fill: {_stop_rule(kind, side, basis, strat)} "
                f"({basis} basis)")
    floor_txt = "never closer than " + ", ".join(floor_bits) if floor_bits else "its floor"
    if found is not None and stop_dist is not None:
        if stop_dist > found * 1.1:
            stop_txt += (f". The setup's own stop was {_pct(found)} from the decision price; the book moved it out "
                         f"to its floor ({floor_txt})")
        else:
            stop_txt += (f". The setup's own stop ({_pct(found)} from the decision price) already cleared the "
                         f"book's floor ({floor_txt})")
    elif retest:
        stop_txt += ". A retest uses the wider of the setup's stop and the retest extreme less 0.25 ATR(15m)"
    size.append(stop_txt + ".")
    buffer = _f(risk.get("liq_buffer")) or 2.0
    share = stop_dist / liq_dist if stop_dist is not None and liq_dist else None
    size.append(f"Liquidation {_px(liq)}, {_pct(liq_dist)} away at {_x(lev)}: the stop sits {_pct(share, 0)} of the "
                f"way there (the rule allows at most {100 / buffer:.0f}%).")
    mmr = _num_map(pcfg.get("maintenance_margin")).get(sym)
    maxl = _num_map(pcfg.get("max_leverage")).get(sym)
    rows, _ok = (_ladder(plan, side, sym, risk, costs, mmr, maxl) if plan is not None
                 else ([(f"{_x(lev)}: the plan's leverage", f"{_x(lev)}")], False))
    steps = [long for long, _ in rows]
    shorts = [short for _, short in rows]
    if len(shorts) > _SHORT_RUNGS:        # a long ladder: how many rungs were passed over, the last one and the choice
        shorts = [f"{len(shorts) - 2} higher rungs skipped"] + shorts[-2:]
    compact = ", ".join(shorts)
    size.append(f"Leverage {_x(lev)}. " + "; ".join(steps) + ".")
    margin = _f(getattr(pos, "margin", None))
    notional = _f(meta.get("notional"))
    qty = _f(getattr(pos, "qty0", None)) or _f(getattr(pos, "qty", None))
    size.append(f"Margin {_usd(margin)}, notional {_usd(notional)} ({qty:.6g} {sym})." if qty is not None
                else f"Margin {_usd(margin)}, notional {_usd(notional)}.")
    r_usd = _f(getattr(pos, "r_usd", None))
    cost_usd, cost_r = _f(meta.get("cost_usd")), _f(meta.get("cost_r"))
    fees_est = _f(getattr(plan, "fees_est", None)) if plan is not None else None
    size.append(f"Planned loss {_usd(r_usd)} if the stop fills = 1R here, fees ({_usd(fees_est)}) and stop slippage "
                f"included; modelled costs {_usd(cost_usd)} ({_pct(cost_r, 0)} of R).")
    be, trail_r = exits_cfg.get("breakeven_at_r"), _f(exits_cfg.get("trail_after_r"))
    hold, hold_proven = exits_cfg.get("max_hold_h"), exits_cfg.get("max_hold_trailing_h")
    rides = _f(be) is None and hold is None and hold_proven is None      # only the stop ends the trade
    if target is not None and rides:
        size.append(f"Next level {_px(target)} ({_level_name(target_kind) if target_kind else 'the next level'}): "
                    f"this book takes no profit there, only the trailing stop ends the trade.")
    elif target is not None:
        reward = abs(target - entry) * qty if entry and qty else None
        size.append(f"Target {_px(target)} ({_level_name(target_kind) if target_kind else 'the next level'}): about "
                    f"{_usd(reward)} before costs if reached; exits follow the book's breakeven and trail rules.")
    partial_px = _f(getattr(pos, "partial_px", None))
    if partial_px is not None:
        size.append(f"Partial: {_f(getattr(pos, 'partial_pct', 0.0)) * 100:.0f}% comes off at {_px(partial_px)}.")
    trail_mult, trail_tf = _f(exits_cfg.get("trail_atr_mult")), exits_cfg.get("trail_tf")
    limit = ("no time limit" if hold is None and hold_proven is None
             else f"max hold {hold} h (or {hold_proven} h once proven)")
    if trail_r is None:
        size.append("Management: the book's exit rules.")
    elif rides and trail_mult is not None and exits_cfg.get("trail_mode") == "chandelier":
        size.append(f"Management: no breakeven, the stop trails {trail_mult:g} ATR({trail_tf}) behind the best price "
                    f"from {trail_r:g}R, {limit}.")
    else:
        size.append(f"Management: breakeven {'at ' + format(be, 'g') + 'R' if _f(be) is not None else 'off'}, trail "
                    f"from {trail_r:g}R, {limit}.")

    head = (f"{side.upper() if isinstance(side, str) else 'n/a'} {sym} {_KIND_WORDS.get(kind, kind)} · {book} · "
            f"{_x(lev)}")
    short = "\n".join([
        f"Why: {_KIND_WORDS.get(kind, kind)} {side}, {score_word} ({parts}).",
        chain[0],
        f"Size: stop {_px(stop)} ({_pct(stop_dist)} away), {_x(lev)} ({compact})"
        + f", margin {_usd(margin)}, notional {_usd(notional)}, risk {_usd(r_usd)} = 1R (costs {_usd(cost_usd)}).",
        f"Liq {_px(liq)} ({_pct(liq_dist)} away)." + (f" Target {_px(target)} ({room:.1f}R)." if target is not None
                                                      and room is not None else " No level ahead (open sky)."),
    ] + ([f"Ignored warning: {_plain(blockers.get(ignored[0]), 120)}."] if ignored else []))
    full = "\n".join(
        [f"### {stamp(pos.opened_at, tz, day=True)} · ENTRY {head}", "",
         f"- **Signals**: {score_word} ({parts}); {_signals_line(feat)}."]
        + ([f"- **Setup reasons**: " + " · ".join(reasons) + "."] if reasons else [])
        + [f"- **Reasoning**: " + " ".join(chain)]
        + [f"- **Size**: " + " ".join(size)]
        + [f"- {GLOSS_R}", "", ""])
    data = {"type": "entry", "ts": _json(pos.opened_at), "book": book, "symbol": sym, "side": side, "kind": kind,
            "id": getattr(pos, "id", ""), "trigger_id": getattr(pos, "trigger_id", ""), "score": _json(sc),
            "components": _json(dict(_num_map(getattr(decision, "components", None)))),
            "entry": _json(entry), "stop": _json(stop), "stop_pct": _json(stop_dist), "setup_stop_pct": _json(found),
            "liq": _json(liq), "liq_pct": _json(liq_dist), "leverage": _json(lev), "ladder": steps,
            "margin": _json(margin), "notional": _json(notional), "r_usd": _json(r_usd), "cost_usd": _json(cost_usd),
            "target": _json(target), "room_r": _json(room), "regime": regime, "bias": _json(bias),
            "ignored_warnings": ignored, "basis": basis, "maker": maker, "short": short}
    info = EntryInfo(kind=kind, regime=regime, score=sc, blockers=dict(blockers), ignored=ignored,
                     liq_dist=liq_dist, stop_dist=stop_dist, leverage=lev, target=target)
    return Note("entry", float(pos.opened_at), book, sym, short, full, data), info


# --------------------------------------------------------------------------------------------- #
# exits

_STOP_LABELS = {"stop_initial": "initial", "stop_breakeven": "breakeven", "stop_trail": "trail",
                "trend_flip": "trend flip"}


def _stop_rows(pos: Position | None) -> list[tuple[float, float, str]]:
    out = []
    for row in (list(getattr(pos, "stops", None) or []) if pos is not None else []):
        try:
            t, price, why = row
        except (TypeError, ValueError):
            continue
        if _f(t) is None or _f(price) is None:
            continue
        out.append((float(t), float(price), _STOP_LABELS.get(why, str(why))))
    return out


def _stop_path(pos: Position | None, tz) -> list[str]:
    """How the stop moved, oldest first: the first row, the first move of each new kind (breakeven, trail,
    trend flip), the newest STOP_PATH_MAX - 2 rows, and how many moves were left out between them."""
    rows = _stop_rows(pos)
    if not rows:
        return []
    keep: set[int] = {0}
    seen = {rows[0][2]}
    for i, (_t, _price, label) in enumerate(rows):
        if label not in seen:
            seen.add(label)
            keep.add(i)
    keep.update(range(max(0, len(rows) - (STOP_PATH_MAX - 2)), len(rows)))
    out, last = [], -1
    for i in sorted(keep):
        if i - last > 1:
            out.append(f"… {i - last - 1} more move{'s' if i - last - 1 != 1 else ''} …")
        t, price, label = rows[i]
        out.append(f"{stamp(t, tz)} {_px(price)} ({label})")
        last = i
    return out


def _stop_summary(pos: Position | None) -> str:
    """One short line: initial -> breakeven -> N trail moves -> last stop."""
    rows = _stop_rows(pos)
    if len(rows) < 2:
        return ""
    counts: dict[str, int] = {}
    for _t, _price, label in rows[1:]:
        counts[label] = counts.get(label, 0) + 1
    moves = ", ".join(f"{label} x{n}" if n > 1 else label for label, n in counts.items())
    return f"stop {_px(rows[0][1])} ({rows[0][2]}) → {moves} → {_px(rows[-1][1])}"


def _proven(pos: Position | None) -> bool:
    return bool(pos is not None and (getattr(pos, "trail_active", False) or getattr(pos, "breakeven_done", False)))


def lessons(trade: ClosedTrade, pos: Position | None, info: EntryInfo | None, vcfg: Mapping) -> list[str]:
    """The "what this teaches" lines: fixed templates filled from the trade's own numbers, in rule order,
    ending with the caveat that one trade proves nothing (except for closes that say nothing about the
    strategy: a data gap, or the end of a backtest)."""
    reason = getattr(trade, "reason", "")
    r = _f(getattr(trade, "r_multiple", None))
    mfe = _f(getattr(trade, "mfe_r", None))
    hold = _f(getattr(trade, "hold_s", None))
    meta = _num_map(getattr(trade, "meta", None))
    exits_cfg = _num_map(vcfg.get("exits"))
    strat = _num_map(vcfg.get("strategy"))
    out: list[str] = []
    if reason == "risk_off":
        out.append("A stretch of data could not be checked, so the desk closed at the worse of the stop and the "
                   "next price; this result says nothing about the setup." if meta.get("gap_unreplayable")
                   else "A protection closed it; this result says little about the setup.")
        return out
    if reason == "end_of_data":
        return ["The backtest ended with this position open; it is marked at the last close, so treat it as "
                "unfinished."]
    if reason == "manual":
        return ["Closed by hand; it says nothing about the rules."]
    loss = r is not None and r < -0.05 or (r is None and (_f(getattr(trade, "net", None)) or 0) < 0)
    kind = info.kind if info is not None else getattr(trade, "kind", "")
    regime = info.regime if info is not None else None
    if reason == "liquidation":
        if meta.get("funding_exhausted"):
            out.append("Funding payments used up the isolated margin before the stop was hit.")
        else:
            liq_d = info.liq_dist if info is not None else None
            stop_d = info.stop_dist if info is not None else None
            out.append(f"The price reached the liquidation price ({_pct(liq_d)} away at "
                       f"{_x(info.leverage if info else getattr(trade, 'leverage', None))}) before the stop "
                       f"({_pct(stop_d)} away) could fill: a fast move or a gap skipped the stop, and the whole "
                       f"margin was lost ({_r(r)} instead of about -1R). A lower rung would have put liquidation "
                       f"further away for the same planned loss.")
    elif reason in ("stop_initial", "trend_flip") and loss:
        minutes = hold / 60.0 if hold is not None else None
        fast = minutes is not None and minutes <= FAST_STOP_MIN
        if kind in ("breakout", "donchian") and regime in ("range", "chop"):
            out.append(f"Breakouts against a {_REGIME_WORDS[regime]} regime failed here (stopped after "
                       f"{_dur(hold)}).")
        elif fast:
            out.append(f"The idea was wrong quickly: the stop was hit {_dur(hold)} after the entry.")
        else:
            out.append(f"The stop held for {_dur(hold)} before the price came back to it.")
        if reason == "trend_flip":
            out.append("The trend turned against the position; the stop was tightened and then hit.")
        if r is not None and r < -1.3:
            out.append(f"The price jumped through the stop: the fill came at {_r(r)} instead of about -1R. A stop "
                       f"caps the loss only when the price trades through it.")
        if mfe is not None and mfe >= 1.0 and not _proven(pos):
            be = exits_cfg.get("breakeven_at_r")
            be_txt = f"{be:g}R and a confirmed 15m swing" if _f(be) is not None else "never (this book has no breakeven)"
            out.append(f"It was {_r(mfe)} at best and still lost: the stop never moved (breakeven needs {be_txt}; the "
                       f"trail starts at {exits_cfg.get('trail_after_r')}R).")
    elif reason == "stop_breakeven":
        out.append(f"Breakeven did its job: once the trade had paid enough the stop moved to entry plus costs, so "
                   f"the reversal cost about nothing ({_r(r)})." + (f" It reached {_r(mfe)} first." if mfe else ""))
    elif reason == "stop_trail":
        if mfe is not None and r is not None and mfe > 0:
            back = mfe - r
            mult, tf = exits_cfg.get("trail_atr_mult"), exits_cfg.get("trail_tf", "15m")
            how = (f" This book trails {mult:g} ATR({tf}) behind the best price, so a pullback that size ends the "
                   f"trade." if _f(mult) is not None and exits_cfg.get("trail_mode", "chandelier") == "chandelier"
                   else "")
            if back >= 0.5 * mfe:
                out.append(f"The trail let back {back:.2f}R of a {_r(mfe)} peak (the peak is on price, before "
                           f"costs).{how}")
            else:
                out.append(f"The trail kept {_r(r)} of a {_r(mfe)} peak.{how}")
        else:
            out.append("The trailing stop closed it.")
    elif reason in ("take_profit", "partial"):
        out.append(f"The target was reached ({_r(r)} on the piece).")
    elif reason == "time":
        limit = exits_cfg.get("max_hold_trailing_h") if _proven(pos) else exits_cfg.get("max_hold_h")
        why = ("it had a trail or a real breakeven, so it got the longer hold" if _proven(pos)
               else "it never proved itself (no breakeven or trail), so it got the short hold")
        out.append(f"The time limit ({limit} h) ran out with the trade at {_r(r)}: {why}.")
    elif reason == "event":
        out.append("Flattened before a high-impact release, as this book's event policy says; the move after the "
                   "release is not counted.")
    if loss and info is not None and info.ignored:
        for code in info.ignored[:2]:
            out.append(f"It lost after a warning this book ignores and base refuses: "
                       f"{_plain(info.blockers.get(code), 140)} ({code}).")
    elif not loss and r is not None and r > 0.05 and info is not None and info.ignored:
        out.append(f"It won despite the warning base refuses: {_plain(info.blockers.get(info.ignored[0]), 140)}.")
    if pos is not None and _num_map(getattr(pos, "meta", None)).get("event_protect"):
        out.append("An event protect had moved the stop to breakeven before a release.")
    out.append(TEACH_CAVEAT)
    return out


def explain_exit(trade: ClosedTrade, pos: Position | None, vcfg: Mapping, pcfg: Mapping,
                 info: EntryInfo | None = None) -> Note:
    """A final close (the combined row of the whole position when the caller has it, else the last piece),
    read beside the Position it closed (its stop history and flags) and what the journal kept from its
    entry."""
    tz = pcfg.get("timezone")
    book = str(vcfg.get("name") or getattr(trade, "variant", "") or "n/a")
    sym, side = str(getattr(trade, "symbol", "") or "n/a"), getattr(trade, "side", None)
    reason = getattr(trade, "reason", "")
    meta = _num_map(getattr(trade, "meta", None))
    net, r = _f(getattr(trade, "net", None)), _f(getattr(trade, "r_multiple", None))
    gross, fees, funding = (_f(getattr(trade, k, None)) for k in ("gross", "fees", "funding"))
    entry, exit_px = _f(getattr(trade, "entry", None)), _f(getattr(trade, "exit", None))
    hold = _f(getattr(trade, "hold_s", None))
    mfe, mae = _f(getattr(trade, "mfe_r", None)), _f(getattr(trade, "mae_r", None))
    r_usd = _f(meta.get("r_usd"))
    outcome = getattr(trade, "outcome", "n/a")
    path = _stop_path(pos, tz)
    flags = []
    if pos is not None:
        if getattr(pos, "breakeven_done", False):
            flags.append("breakeven reached")
        if getattr(pos, "trail_active", False):
            flags.append("trail active")
        if getattr(pos, "flipped", False):
            flags.append("trend flipped against it")
        if getattr(pos, "partial_done", False):
            flags.append("partial taken")
        if _num_map(getattr(pos, "meta", None)).get("event_protect"):
            flags.append("event protect")
    how = EXIT_MEANINGS.get(reason, str(reason).replace("_", " "))
    slip = None
    if reason in ("stop_initial", "stop_breakeven", "stop_trail", "trend_flip") and pos is not None:
        stop_px = _f(getattr(pos, "stop", None))
        qty = _f(getattr(trade, "qty", None))
        if stop_px is not None and exit_px is not None and qty is not None:
            slip = abs(stop_px - exit_px) * qty
            how += f" at {_px(stop_px)} (filled {_px(exit_px)}, {_usd(slip)} of slippage on this size)"
    teach = lessons(trade, pos, info, vcfg)
    pieces = meta.get("pieces")
    result = (f"{_usd(net, signed=True)} = {_r(r)} after fees {_usd(fees)} and funding {_usd(funding)} "
              f"(price move {_usd(gross, signed=True)}; 1R = {_usd(r_usd)})")
    short = "\n".join([
        f"Why it closed: {how}.",
        f"In {_px(entry)} → out {_px(exit_px)} after {_dur(hold)}. Net {_usd(net, signed=True)} = {_r(r)} "
        f"(fees {_usd(fees)}, funding {_usd(funding)}).",
        (f"Best {_r(mfe)}, worst {_r(mae)}." if mfe is not None or mae is not None else "")
        + (f" Path: {_stop_summary(pos)}." if _stop_summary(pos) else ""),
        f"Lesson: {teach[0]}" + (f" {TEACH_CAVEAT}" if teach[-1] == TEACH_CAVEAT and teach[0] != TEACH_CAVEAT else ""),
    ])
    short = "\n".join(line for line in short.split("\n") if line.strip())
    head = (f"EXIT {sym} {side or 'n/a'} · {book} · {how.split(' at ')[0]} · {_usd(net, signed=True)} ({_r(r)})")
    full = "\n".join(
        [f"### {stamp(getattr(trade, 'closed_at', None), tz, day=True)} · {head}", "",
         f"- **What happened**: {how}." + (f" State before the exit: {', '.join(flags)}." if flags else ""),
         f"- **Stop path**: {' → '.join(path)}." if path else "- **Stop path**: not recorded (the position was "
                                                              "restored or the history was trimmed).",
         f"- **Prices**: in {_px(entry)}, out {_px(exit_px)}, held {_dur(hold)}"
         + (f", {pieces} pieces" if isinstance(pieces, int) and pieces > 1 else "") + ".",
         f"- **Result**: {result}; outcome {outcome}.",
         f"- **Excursion**: best {_r(mfe)}, worst {_r(mae)} before the exit (on price, before costs).",
         "- **What this teaches**: " + " ".join(teach),
         f"- {GLOSS_R}", "", ""])
    data = {"type": "exit", "ts": _json(getattr(trade, "closed_at", None)), "book": book, "symbol": sym,
            "side": side, "kind": getattr(trade, "kind", ""), "id": getattr(trade, "id", ""), "reason": reason,
            "entry": _json(entry), "exit": _json(exit_px), "hold_s": _json(hold), "net": _json(net), "r": _json(r),
            "gross": _json(gross), "fees": _json(fees), "funding": _json(funding), "r_usd": _json(r_usd),
            "slippage_usd": _json(slip), "mfe_r": _json(mfe), "mae_r": _json(mae), "stop_path": path,
            "flags": flags, "teaches": teach, "outcome": outcome, "short": short}
    return Note("exit", float(getattr(trade, "closed_at", 0.0) or 0.0), book, sym, short, full, data)


def explain_partial(piece: ClosedTrade, pos: Position | None, vcfg: Mapping, pcfg: Mapping) -> Note:
    """A piece that leaves part of the position open."""
    tz = pcfg.get("timezone")
    book = str(vcfg.get("name") or getattr(piece, "variant", "") or "n/a")
    sym, side = str(getattr(piece, "symbol", "") or "n/a"), getattr(piece, "side", None)
    net, r = _f(getattr(piece, "net", None)), _f(getattr(piece, "r_multiple", None))
    exit_px, qty = _f(getattr(piece, "exit", None)), _f(getattr(piece, "qty", None))
    left = _f(getattr(pos, "qty", None)) if pos is not None else None
    stop = _f(getattr(pos, "stop", None)) if pos is not None else None
    reason = getattr(piece, "reason", "partial")
    short = (f"Why: {EXIT_MEANINGS.get(reason, reason)} at {_px(exit_px)} after {_dur(getattr(piece, 'hold_s', None))}: "
             f"{_usd(net, signed=True)} = {_r(r)} on this piece ({qty:.6g} {sym})."
             if qty is not None else f"Why: {EXIT_MEANINGS.get(reason, reason)} at {_px(exit_px)}.")
    short += (f"\nThe rest ({left:.6g} {sym}) stays open with the stop at {_px(stop)}." if left is not None
              else "\nThe rest stays open.")
    full = "\n".join([f"### {stamp(getattr(piece, 'closed_at', None), tz, day=True)} · PARTIAL {sym} "
                      f"{side or 'n/a'} · {book} · {_usd(net, signed=True)} ({_r(r)})", "",
                      f"- {short.replace(chr(10), ' ')}",
                      f"- Taking part of a winner locks in profit and lets the rest follow the stop; whether it "
                      f"pays more than holding the whole position is what the `scale` book measures. {TEACH_CAVEAT}",
                      f"- {GLOSS_R}", "", ""])
    data = {"type": "partial", "ts": _json(getattr(piece, "closed_at", None)), "book": book, "symbol": sym,
            "side": side, "id": getattr(piece, "id", ""), "reason": reason, "exit": _json(exit_px), "qty": _json(qty),
            "net": _json(net), "r": _json(r), "left": _json(left), "stop": _json(stop), "short": short}
    return Note("partial", float(getattr(piece, "closed_at", 0.0) or 0.0), book, sym, short, full, data)


# --------------------------------------------------------------------------------------------- #
# skips, waiting orders and roll-ups

def explain_skips(decisions: Sequence[Decision], tz: str | None, queued: Iterable[str] = ()) -> Note:
    """One compact line for one setup: which books skipped it, grouped by code with the code's meaning and
    an example of the books' own sentence (the values behind it), and which books queued an entry."""
    first = decisions[0]
    sym, side, kind = first.symbol, first.side or "n/a", first.kind or "setup"
    sc = _f(first.score)
    by_code: dict[str, list[Decision]] = {}
    for d in decisions:
        by_code.setdefault(d.code, []).append(d)
    order = sorted(by_code, key=lambda c: (-len(by_code[c]), c))
    groups = []
    for code in order:
        ds = by_code[code]
        books = ", ".join(d.variant for d in ds[:4]) + (f" and {len(ds) - 4} more" if len(ds) > 4 else "")
        meaning = CODE_MEANINGS.get(code, code)
        example = _plain(ds[0].reason, 140)
        groups.append(f"{code} x{len(ds)} [{books}]: {meaning}" + (f" ({example})" if example and example != meaning
                                                                   else ""))
    queued = list(queued)
    tail = f" · queued an entry: {', '.join(queued)}" if queued else ""
    line = (f"- {stamp(first.ts, tz)} · SKIP {sym} {side} {_KIND_WORDS.get(kind, kind)}"
            f"{f' score {sc:.1f}' if sc is not None else ''} · " + "; ".join(groups) + tail)
    data = {"type": "skips", "ts": _json(first.ts), "symbol": sym, "side": first.side, "kind": first.kind,
            "score": _json(sc), "trigger_id": first.trigger_id,
            "books": {d.variant: {"code": d.code, "reason": _plain(d.reason, 200)} for d in decisions},
            "queued": queued}
    return Note("skips", float(first.ts), "", sym, line, line, data)


def explain_order_end(decision: Decision, tz: str | None, *, created_at: float | None = None,
                      retest: bool | None = None) -> Note:
    """A waiting entry that ended without a fill: expired, cancelled for an event window, the price moved,
    the risk gate or the broker refused it at the fill, or the desk stopped."""
    d = decision
    waited = (d.ts - created_at) if created_at is not None and _f(created_at) is not None else None
    what = "retest limit" if retest else "market entry" if retest is False else "waiting entry"
    meaning = CODE_MEANINGS.get(d.code, d.code)
    extra = ""
    if d.code == "event":
        extra = " The level is free again once the window is over (a safety cancel does not use it up)."
    elif d.code == "expired":
        extra = (" A retest that never comes is a missed trade, not a loss." if retest else
                 " No trade printed in time, so nothing was bought.")
    elif d.code == "moved":
        extra = " Re-planned at the fill price, the stop or the room no longer fit, so the order was dropped."
    line = (f"- {stamp(d.ts, tz)} · ORDER ENDED {d.symbol} {d.side or 'n/a'} {_KIND_WORDS.get(d.kind or '', d.kind or '')} "
            f"· {d.variant}: the {what} ended ({d.code}): {meaning}"
            + (f" ({_plain(d.reason, 160)})" if _plain(d.reason) and _plain(d.reason) != meaning else "")
            + (f" after {_dur(waited)}" if waited is not None else "") + "." + extra)
    data = {"type": "order", "ts": _json(d.ts), "book": d.variant, "symbol": d.symbol, "side": d.side,
            "kind": d.kind, "code": d.code, "reason": _plain(d.reason, 200), "waited_s": _json(waited),
            "retest": retest, "trigger_id": d.trigger_id}
    return Note("order", float(d.ts), d.variant, d.symbol, line, line, data)


def explain_rollup(start: float, end: float, counts: Mapping[tuple[str, str], int], tz: str | None,
                   repeats: int = 0) -> Note:
    """The hour's skip counts by code (all books), then per book."""
    total: dict[str, int] = {}
    per_book: dict[str, dict[str, int]] = {}
    for (book, code), n in counts.items():
        total[code] = total.get(code, 0) + n
        per_book.setdefault(book, {})[code] = per_book.setdefault(book, {}).get(code, 0) + n
    codes = ", ".join(f"{c} {n}" for c, n in sorted(total.items(), key=lambda kv: (-kv[1], kv[0])))
    books = " · ".join(f"{b}: " + ", ".join(f"{c} {n}" for c, n in sorted(cs.items(), key=lambda kv: (-kv[1], kv[0])))
                       for b, cs in sorted(per_book.items()))
    line = (f"- {stamp(start, tz)}–{stamp(end, tz)} · SKIPS this hour, all books: {codes or 'none'}"
            + (f" (+{repeats} repeated setups not listed)" if repeats else "") + (f" · {books}" if books else ""))
    data = {"type": "rollup", "ts": _json(start), "end": _json(end), "total": total, "books": per_book,
            "repeats": repeats}
    return Note("rollup", float(start), "", "", line, line, data)

