"""Statistics for the perps paper desk (docs/PERPS_SPEC.md 6.13 and section 7).

Books are judged on positions, in R, with an honest interval, so one lucky week never looks like an edge.
Everything here is pure: no file, clock or network, and the only randomness is random.Random(seed), so
the same rows always give the same report. Sums use math.fsum, so no figure depends on the row order.

Choices the spec leaves open:
- A position is every row with one ClosedTrade.id, deduplicated by (id, piece) with the first row kept.
  A combined row (piece 0) already covers its whole position and wins over pieces of the same id; a row
  without an id is a position of its own. A position whose last piece is a partial is still open and is
  left out everywhere, so a half-finished trade never counts as a result.
- R of a position = net / meta["r_usd"]; without a usable r_usd it is unknown (None) and the outcome
  goes by net (ClosedTrade.outcome). A combined row without r_usd keeps its own R, which is already a
  whole-position R.
- Rows are data, not trusted blindly: a missing, non-numeric or non-finite money field counts as 0.0
  (and makes that position's R unknown), group labels are stripped of control characters and cut to 40
  characters, and nothing raises on a damaged row. A number beyond 1e15 in size is damaged too: no price,
  size, amount, R or timestamp in seconds comes near it, and two of them would overflow a sum. A share
  or ratio that comes out beyond it (a few dollars over a dust notional or r_usd) is left out the same way.
  Wrong arguments (time zone, level, costs) raise ValueError, because they are the caller's mistake, not
  market data.
- bootstrap_ci resamples UTC days of entry and also gives None when the positions fall on fewer than two
  days: a single block resamples to a zero-width interval, which would claim a certainty nobody has.
- max_drawdown is in dollars and max_drawdown_pct in percent of the running peak (4.2 = 4.2%), as in
  the meme-coin report; drawdown_basis is "equity" for the mark-to-market series and "closed" otherwise.
"""
from __future__ import annotations

import math
import random
import statistics
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ctmc.perps.config import PERPS_DEFAULTS
from ctmc.perps.models import (EXIT_REASONS, SCRATCH_R, SETUP_KINDS, SIDES, STOP_BASES, STOP_REASONS, SYMBOLS,
                               ClosedTrade, ShadowOutcome)

__all__ = ["EXIT_BOOKS", "attribution", "bootstrap_ci", "by_day", "compare", "equity_at", "equity_curve",
           "positions_from_pieces", "slippage_stress", "summarize", "verdict"]

# Exit books keep the base entries and change only the management, so they are judged on the setups both
# took (compare()["shared"]); every other book filters or sizes entries.
EXIT_BOOKS = frozenset({"stop5m", "retest", "no_be", "quick", "ride", "scale", "flat_events"})

_UNKNOWN = "unknown"
_MAX_LABEL = 40                       # group labels end up in Telegram
_MAX_ABS = 1e15                       # beyond this a number is damaged: math.fsum raises on an overflowing sum
_DAY_S = 86400.0
_JUDGE_TRADES, _JUDGE_LOSSES = 100, 30        # section 7: below this a book is "too early to tell"
_WORSE_R = -1.25                      # a loss this deep means the stop did not hold
_CONCENTRATED = 0.6                   # one symbol carrying more than this share of the profit
_BOOT_LEVEL, _BOOT_N, _BOOT_SEED, _BOOT_MIN = 0.95, 2000, 7, 10
_SCORE_ORDER = tuple(f"{lo}-{lo + 10}" for lo in range(0, 100, 10))
# The leverage rungs of 6.8 at the default costs (a planned loss of 100 x L x (stop + 0.15%) within the
# cap): 20x fits stops up to 0.60%, 10x up to 1.35%, 5x up to 2.85%; a wider stop is skipped (loss_cap).
_STOP_BANDS = ((0.006, "below 0.6%"), (0.0135, "0.6-1.35%"), (0.0285, "1.35-2.85%"))
_WIDER = "wider"
# Attribution feature buckets: where to find the value (flat digest key first, then the Snapshot-style
# nested digest), its bucket labels in order and, for the three-way bands, (lo, hi, valid min, valid max).
_FEATURES: dict[str, tuple[tuple[str, str], tuple[str, ...], tuple[float, float, float, float] | None]] = {
    "news_count_1h": (("news", "count_1h"), ("0", "1-2", "3+"), None),
    "news_sentiment_1h": (("news", "sentiment_1h"), ("below -0.2", "-0.2 to 0.2", "above 0.2"),
                          (-0.2, 0.2, -1.0, 1.0)),
    "fed_cut_next": (("polymarket", "fed_cut_next"), ("below 0.3", "0.3-0.7", "above 0.7"), (0.3, 0.7, 0.0, 1.0)),
    "fed_cut_d24h": (("polymarket", "fed_cut_d24h"), ("below -0.05", "-0.05 to 0.05", "above 0.05"),
                     (-0.05, 0.05, -1.0, 1.0)),
}


# --- reading untrusted rows ------------------------------------------------------------------

def _fin(x: object) -> float | None:
    """A finite float of a possible size, else None: bools, text, None, NaN, infinities and numbers beyond
    1e15 are unknown, never a number, so no sum or mean of them can overflow."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        v = float(x)
    except OverflowError:
        return None
    return v if math.isfinite(v) and abs(v) <= _MAX_ABS else None


def _pos(x: object) -> float | None:
    v = _fin(x)
    return v if v is not None and v > 0 else None


def _money(x: object) -> float:
    """A money field for a sum: a damaged one counts as 0.0 rather than poisoning the total with NaN."""
    v = _fin(x)
    return 0.0 if v is None else v


def _first(values) -> object:
    return next((v for v in values if v is not None), None)


def _or_nan(x: float | None) -> float:
    return math.nan if x is None else x


def _mean(xs: Sequence[float]) -> float | None:
    return math.fsum(xs) / len(xs) if xs else None


def _get(obj: object, name: str, default: object = None) -> object:
    """Read a field without trusting the row: a missing or broken attribute is just unknown."""
    try:
        return getattr(obj, name, default)
    except Exception:  # noqa: BLE001 - a broken property on a damaged row must not stop a report
        return default


def _meta(obj: object) -> dict:
    m = _get(obj, "meta")
    return m if isinstance(m, dict) else {}


def _rows(items: object) -> list:
    if items is None or isinstance(items, (str, bytes)):
        return []
    try:
        return list(items)
    except TypeError:
        return []


def _text(x: object) -> str:
    return x if isinstance(x, str) else ""


def _label(x: object) -> str:
    """A grouping key safe to show the owner: control and format characters removed, at most 40 long."""
    if not isinstance(x, str):
        return _UNKNOWN
    clean = "".join(ch for ch in x if not unicodedata.category(ch).startswith("C")).strip()[:_MAX_LABEL]
    return clean or _UNKNOWN


def _piece(x: object) -> int:
    if isinstance(x, bool):
        return 0
    if isinstance(x, int):
        return x if x >= 0 else 0
    v = _fin(x)
    return int(v) if v is not None and v >= 0 and v == int(v) else 0


def _flag(x: object) -> bool:
    return x is True or (isinstance(x, int) and not isinstance(x, bool) and x == 1)


def _tkey(t: float) -> tuple[int, float]:
    """Sort key that puts unknown (NaN) times last instead of scrambling the order."""
    return (0, t) if math.isfinite(t) else (1, 0.0)


def _day(*stamps: object) -> int | None:
    """The UTC day (days since 1970) of the first known timestamp."""
    for ts in stamps:
        t = _fin(ts)
        if t is not None:
            return int(t // _DAY_S)
    return None


def _defaults(*path: str, fallback: object) -> object:
    node: object = PERPS_DEFAULTS
    for key in path:
        if not isinstance(node, Mapping) or key not in node:
            return fallback
        node = node[key]
    return node


_BOOK_ORDER: tuple[str, ...] = tuple(k for k in _defaults("variants", fallback={}) if isinstance(k, str))
_BASE_BASIS = _defaults("strategy", "stop_basis", fallback=STOP_BASES[0])
if _BASE_BASIS not in STOP_BASES:
    _BASE_BASIS = STOP_BASES[0]
# A trigger id can come back after trigger_ttl_h, so the same id further apart than that is another setup.
_PAIR_WINDOW_S = (_pos(_defaults("strategy", "trigger_ttl_h", fallback=4)) or 4.0) * 3600.0


# --- argument checks (the caller's mistakes raise) -------------------------------------------

def _zone(tz: object) -> ZoneInfo:
    if not isinstance(tz, str) or not tz:
        raise ValueError(f"time zone must be an IANA name such as America/Los_Angeles, got {tz!r}")
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
        raise ValueError(f"unknown time zone {tz!r}") from e


def _check_level(level: object) -> float:
    v = _fin(level)
    if v is None or not 0.0 < v < 1.0:
        raise ValueError(f"confidence level must be between 0 and 1, got {level!r}")
    return v


def _check_draws(n: object, seed: object) -> None:
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValueError(f"the number of resamples must be a whole number of at least 1, got {n!r}")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError(f"the seed must be a whole number so the interval is repeatable, got {seed!r}")


def _check_equity(x: object) -> float:
    v = _fin(x)
    if v is None:
        raise ValueError(f"starting equity must be a finite number no larger than 1e15, got {x!r}")
    return v


# --- positions -------------------------------------------------------------------------------

def _combine(rows: list, whole: bool) -> ClosedTrade:
    """One row for a whole position from its pieces (in piece order), or a clean copy of a combined row."""
    first, last = rows[0], rows[-1]
    metas = [_meta(row) for row in rows]
    meta: dict = {}
    for m in metas:
        meta.update(m)
    r_usd = _first(_pos(m.get("r_usd")) for m in metas)
    cost = _first(c if c is not None and c >= 0 else None for c in (_fin(m.get("cost_usd")) for m in metas))
    for key, value in (("r_usd", r_usd), ("cost_usd", cost)):
        if value is None:
            meta.pop(key, None)
        else:
            meta[key] = value
    if whole:
        k = meta.get("pieces")
        meta["pieces"] = k if isinstance(k, int) and not isinstance(k, bool) and k >= 1 else 1
    else:
        meta["pieces"] = len(rows)

    nets = [_fin(_get(row, "net")) for row in rows]
    net = math.fsum(v for v in nets if v is not None)
    if any(v is None for v in nets):
        r = None                       # part of the result is unknown, so its size in R is too
    elif r_usd is not None:
        r = _fin(net / r_usd)
    elif whole:
        r = _fin(_get(first, "r_multiple"))
    else:
        r = None

    qtys = [_fin(_get(row, "qty")) for row in rows]
    exits = [_fin(_get(row, "exit")) for row in rows]
    if len(rows) == 1:
        exit_px = exits[0]
    else:
        pairs = [(q, x) for q, x in zip(qtys, exits) if q is not None and q > 0 and x is not None]
        total = math.fsum(q for q, _ in pairs)
        exit_px = _fin(math.fsum(q * x for q, x in pairs) / total) if pairs and total > 0 else None
        if exit_px is None:
            exit_px = _first(reversed(exits))
    opens = [t for t in (_fin(_get(row, "opened_at")) for row in rows) if t is not None]
    closes = [t for t in (_fin(_get(row, "closed_at")) for row in rows) if t is not None]
    return ClosedTrade(
        id=_text(_get(first, "id")), variant=_text(_get(first, "variant")), symbol=_text(_get(first, "symbol")),
        side=_text(_get(first, "side")), opened_at=min(opens) if opens else math.nan,
        closed_at=max(closes) if closes else math.nan,
        entry=_or_nan(_first(_fin(_get(row, "entry")) for row in rows)), exit=_or_nan(exit_px),
        qty=math.fsum(q for q in qtys if q is not None),
        leverage=_or_nan(_first(_fin(_get(row, "leverage")) for row in rows)),
        margin=math.fsum(_money(_get(row, "margin")) for row in rows),
        gross=math.fsum(_money(_get(row, "gross")) for row in rows),
        fees=math.fsum(_money(_get(row, "fees")) for row in rows),
        funding=math.fsum(_money(_get(row, "funding")) for row in rows),
        net=net, r_multiple=r, reason=_text(_get(last, "reason")), score=_or_nan(_fin(_get(first, "score"))),
        kind=_text(_get(first, "kind")), mfe_r=_first(_fin(_get(row, "mfe_r")) for row in reversed(rows)),
        mae_r=_first(_fin(_get(row, "mae_r")) for row in reversed(rows)), partial=False, piece=0,
        trigger_id=_text(_get(first, "trigger_id")), meta=meta)


def _positions(trades: object) -> list[tuple[ClosedTrade, list]]:
    """Finished positions in close-time order, each with the rows it was built from (in piece order)."""
    groups: dict[tuple, list[tuple[int, int, object]]] = {}
    seen: set[tuple[str, int]] = set()
    for i, row in enumerate(_rows(trades)):
        pid, piece = _get(row, "id"), _piece(_get(row, "piece", 0))
        if isinstance(pid, str) and pid:
            if (pid, piece) in seen:
                continue
            seen.add((pid, piece))
            key: tuple = ("id", pid)
        else:
            key = ("row", i)
        groups.setdefault(key, []).append((piece, i, row))
    built = []
    for items in groups.values():
        whole = [it for it in items if it[0] == 0]
        chosen = whole if whole else sorted(items, key=lambda it: (it[0], it[1]))
        if not whole and _flag(_get(chosen[-1][2], "partial", False)):
            continue                   # still open: its last piece left part of the position running
        rows = [it[2] for it in chosen]
        built.append((_combine(rows, whole=bool(whole)), rows, chosen[0][1]))
    built.sort(key=lambda b: (_tkey(b[0].closed_at), _tkey(b[0].opened_at), b[0].id, b[2]))
    return [(p, rows) for p, rows, _ in built]


def positions_from_pieces(trades: Sequence[ClosedTrade]) -> list[ClosedTrade]:
    """One combined row (piece 0) per finished position, in close-time order.

    Pieces of one id add up (gross, fees, funding, net, qty, margin); the earliest open, the latest close
    and the final piece's reason win; exit is the quantity-weighted exit; r_multiple = net / r_usd. Without
    a usable r_usd, a stored combined row keeps its own r_multiple (already a whole-position R) and pieces
    give None; any unknown net makes it None too. meta keeps every piece's notes plus r_usd, cost_usd and
    pieces (the count).
    Unfinished positions (last piece partial) are left out; damaged rows never raise.
    """
    return [p for p, _ in _positions(trades)]


# --- summarize -------------------------------------------------------------------------------

def _ordered(keys: object, preferred: Sequence = ()) -> list:
    """Known keys in their natural order, then any others alphabetically, then "unknown" last."""
    present = set(keys)
    head = [k for k in preferred if k in present]
    rest = sorted((k for k in present if k not in head and k != _UNKNOWN), key=str)
    return head + rest + ([_UNKNOWN] if _UNKNOWN in present else [])


def _by(items: list, key_of, preferred: Sequence = ()) -> dict[object, list]:
    groups: dict[object, list] = {}
    for item in items:
        groups.setdefault(key_of(item), []).append(item)
    return {k: groups[k] for k in _ordered(groups, preferred)}


def _money_stats(group: list[ClosedTrade]) -> dict:
    rs = [p.r_multiple for p in group if p.r_multiple is not None]
    return {"n": len(group), "net": math.fsum(p.net for p in group), "avg_r": _mean(rs)}


def _local(ts: float, zone: ZoneInfo) -> datetime | None:
    t = _fin(ts)
    if t is None:
        return None
    try:
        return datetime.fromtimestamp(t, zone)
    except (OverflowError, OSError, ValueError):
        return None


def _score_bucket(score: object) -> str:
    s = _fin(score)
    if s is None or s < 0 or s > 100:
        return _UNKNOWN
    lo = min(int(s // 10) * 10, 90)
    return f"{lo}-{lo + 10}"


def _notional(p: ClosedTrade) -> float | None:
    v = _pos(p.meta.get("notional"))
    if v is None:
        q, e = _pos(p.qty), _pos(p.entry)
        v = _pos(q * e) if q is not None and e is not None else None
    return v


def _drawdown(values: list[float]) -> tuple[float, float | None]:
    """Deepest fall from a running peak, in dollars and in percent of that peak (None if no peak > 0, or
    if a peak is dust and the percentage comes out absurd or infinite)."""
    peak, worst, worst_pct, known = -math.inf, 0.0, None, True
    for v in values:
        peak = max(peak, v)
        drop = peak - v
        worst = max(worst, drop)
        if peak > 0:
            pct = _fin(drop / peak * 100.0)
            if pct is None:
                known = False
            else:
                worst_pct = pct if worst_pct is None else max(worst_pct, pct)
    return worst, worst_pct if known else None


def _marks(points: object) -> list[tuple[float, float]]:
    """Usable (ts, equity) marks in time order; a damaged mark is skipped."""
    marks = []
    for k, item in enumerate(_rows(points)):
        try:
            ts, eq = item
        except (TypeError, ValueError):
            continue
        ts, eq = _fin(ts), _fin(eq)
        if ts is not None and eq is not None:
            marks.append((ts, k, eq))
    marks.sort()
    return [(ts, eq) for ts, _, eq in marks]


def _series(points: object) -> list[float]:
    return [eq for _, eq in _marks(points)]


def _running(start: float, nets: list[float]) -> list[float]:
    out, total = [], start
    for v in nets:
        total += v
        out.append(total)
    return out


def summarize(trades: Sequence[ClosedTrade], starting_equity: float, tz: str,
              equity_series: Sequence[tuple[float, float]] | None = None) -> dict:
    """The desk's figures for one book. A trade is a position (pieces combined first); means and ratios
    are None when there is nothing to divide by, so empty input gives zeros and None, never an error."""
    zone = _zone(tz)
    start = _check_equity(starting_equity)
    groups = _positions(trades)
    pos = [p for p, _ in groups]
    pieces = [row for _, rows in groups for row in rows]
    n = len(pos)
    outcomes = [p.outcome for p in pos]
    wins = [p.net for p, o in zip(pos, outcomes) if o == "win"]
    losses = [p.net for p, o in zip(pos, outcomes) if o == "loss"]
    rs = [p.r_multiple for p in pos if p.r_multiple is not None]
    net = math.fsum(p.net for p in pos)
    lost = -math.fsum(losses)

    streak = run = 0
    for o in outcomes:                 # close order; a scratch neither extends nor breaks a losing run
        if o == "loss":
            run += 1
            streak = max(streak, run)
        elif o == "win":
            run = 0
    holds = [p.closed_at - p.opened_at for p in pos
             if math.isfinite(p.closed_at) and math.isfinite(p.opened_at) and p.closed_at >= p.opened_at]
    # A quotient over a dust divisor comes out absurd or infinite: _fin leaves it out of the mean.
    cost_r = [v for v in (_fin(p.meta["cost_usd"] / p.meta["r_usd"]) for p in pos
                          if "cost_usd" in p.meta and "r_usd" in p.meta) if v is not None]
    gross_bps, cost_bps = [], []
    for p in pos:
        notional = _notional(p)
        if notional is not None:
            g = _fin(p.gross * 10000.0 / notional)
            c = _fin(p.meta["cost_usd"] * 10000.0 / notional) if "cost_usd" in p.meta else None
            if g is not None:
                gross_bps.append(g)
            if c is not None:
                cost_bps.append(c)
    g_bps, c_bps = _mean(gross_bps), _mean(cost_bps)

    marks = _series(equity_series) if equity_series is not None else []
    basis = "equity" if marks else "closed"
    dd, dd_pct = _drawdown(marks if marks else [start, *_running(start, [p.net for p in pos])])

    def local_key(part: str):
        def key(p: ClosedTrade) -> object:
            moment = _local(p.opened_at, zone)
            if moment is None:
                return _UNKNOWN
            return moment.hour if part == "hour" else moment.weekday()
        return key

    def weekend_key(p: ClosedTrade) -> str:
        moment = _local(p.opened_at, zone)
        return _UNKNOWN if moment is None else "weekend" if moment.weekday() >= 5 else "weekday"

    by_reason = {}
    for code, rows in _by(pieces, lambda row: _label(_get(row, "reason")), EXIT_REASONS).items():
        r_vals = [v for v in (_fin(_get(row, "r_multiple")) for row in rows) if v is not None]
        by_reason[code] = {"n": len(rows), "net": math.fsum(_money(_get(row, "net")) for row in rows),
                           "avg_r": _mean(r_vals)}
    by_symbol = {k: _money_stats(g) for k, g in _by(pos, lambda p: _label(p.symbol), SYMBOLS).items()}
    mfe_after = []
    for row in pieces:
        reason = _get(row, "reason")
        if isinstance(reason, str) and reason in STOP_REASONS:
            v = _fin(_meta(row).get("post_exit_mfe_r"))
            if v is not None:
                mfe_after.append(v)

    profitable = {k: s["net"] for k, s in by_symbol.items() if s["net"] > 0}
    concentration = None
    if profitable:
        order = {s: i for i, s in enumerate(SYMBOLS)}
        top = min(profitable, key=lambda k: (-profitable[k], order.get(k, len(order)), str(k)))
        concentration = {"symbol": top, "share": profitable[top] / math.fsum(profitable.values())}

    summary = {
        "trades": n, "wins": len(wins), "losses": len(losses), "scratches": n - len(wins) - len(losses),
        "win_rate": len(wins) / (len(wins) + len(losses)) if wins or losses else None,
        "net": net, "gross": math.fsum(p.gross for p in pos), "fees": math.fsum(p.fees for p in pos),
        "funding": math.fsum(p.funding for p in pos), "avg_win": _mean(wins), "avg_loss": _mean(losses),
        "profit_factor": math.fsum(wins) / lost if losses and lost > 0 else None,
        "expectancy": net / n if n else None, "expectancy_r": _mean(rs),
        "expectancy_r_se": statistics.stdev(rs) / math.sqrt(len(rs)) if len(rs) >= 2 else None,
        "expectancy_r_ci": _bootstrap([(_day(p.opened_at, p.closed_at), p.r_multiple) for p in pos],
                                      _BOOT_LEVEL, _BOOT_N, _BOOT_SEED),
        "max_drawdown": dd, "max_drawdown_pct": dd_pct, "drawdown_basis": basis,
        "best": max(p.net for p in pos) if pos else None, "worst": min(p.net for p in pos) if pos else None,
        "worst_r": min(rs) if rs else None, "n_worse_1_25r": sum(1 for r in rs if r < _WORSE_R),
        "longest_losing_streak": streak, "avg_hold_h": _mean(holds) / 3600.0 if holds else None,
        "liquidations": sum(1 for p in pos if p.reason == "liquidation"), "cost_r": _mean(cost_r),
        "gross_bps": g_bps, "cost_bps": c_bps, "by_reason": by_reason, "by_symbol": by_symbol,
        "by_side": {k: _money_stats(g) for k, g in _by(pos, lambda p: _label(p.side), SIDES).items()},
        "by_kind": {k: _money_stats(g) for k, g in _by(pos, lambda p: _label(p.kind), SETUP_KINDS).items()},
        "by_hour": {k: _money_stats(g) for k, g in _by(pos, local_key("hour"), range(24)).items()},
        "by_weekday": {k: _money_stats(g) for k, g in _by(pos, local_key("weekday"), range(7)).items()},
        "weekend": {k: _money_stats(g) for k, g in _by(pos, weekend_key, ("weekday", "weekend")).items()},
        "by_score_bucket": {k: _money_stats(g)
                            for k, g in _by(pos, lambda p: _score_bucket(p.score), _SCORE_ORDER).items()},
        "post_exit_mfe_r": statistics.median(mfe_after) if mfe_after else None,
        "viable": g_bps >= 2.0 * c_bps if n and g_bps is not None and c_bps is not None else None,
        "concentration": concentration,
        "concentrated": concentration["share"] > _CONCENTRATED if concentration else None,
    }
    summary["verdict"] = verdict(summary)
    return summary


# --- bootstrap -------------------------------------------------------------------------------

def _quantile(ordered: list[float], q: float) -> float:
    at = q * (len(ordered) - 1)
    lo = math.floor(at)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (at - lo)


def _bootstrap(items: list[tuple[int | None, float | None]], level: float, n: int,
               seed: int) -> tuple[float, float] | None:
    """Percentile interval of the mean by resampling whole UTC days: positions cluster in time and across
    correlated symbols, so resampling single positions would make the interval look too narrow."""
    blocks: dict[int | None, list[float]] = {}
    count = 0
    for day, value in items:
        v = _fin(value)
        if v is not None:
            blocks.setdefault(day, []).append(v)
            count += 1
    if count < _BOOT_MIN or len(blocks) < 2:
        return None
    keys = sorted(blocks, key=lambda d: (d is None, d or 0))
    sums = [math.fsum(blocks[k]) for k in keys]
    sizes = [len(blocks[k]) for k in keys]
    rng = random.Random(seed)
    picks = range(len(keys))
    means = []
    for _ in range(n):
        drawn = rng.choices(picks, k=len(keys))
        means.append(math.fsum(sums[i] for i in drawn) / sum(sizes[i] for i in drawn))
    means.sort()
    tail = (1.0 - level) / 2.0
    return _quantile(means, tail), _quantile(means, 1.0 - tail)


def bootstrap_ci(trades: Sequence[ClosedTrade], level: float = 0.95, n: int = 2000,
                 seed: int = 7) -> tuple[float, float] | None:
    """Interval for expectancy_r from a block bootstrap of whole UTC days (the entry day), n resamples
    drawn with random.Random(seed); None below 10 positions with a known R or on fewer than two days."""
    lvl = _check_level(level)
    _check_draws(n, seed)
    return _bootstrap([(_day(p.opened_at, p.closed_at), p.r_multiple) for p in positions_from_pieces(trades)],
                      lvl, n, seed)


# --- attribution -----------------------------------------------------------------------------

def _codes(raw: object) -> set[str]:
    """Blocker codes from a list (ShadowOutcome), a code -> sentence map (Setup) or a single code."""
    if isinstance(raw, str):
        items: list = [raw]
    elif isinstance(raw, (Mapping, list, tuple, set, frozenset)):
        items = list(raw)
    else:
        items = []
    return {_label(c) for c in items if isinstance(c, str) and c.strip()}


def _r_stats(rs: list[float]) -> dict:
    return {"n": len(rs), "mean_r": _mean(rs)}


def _split(removed: list[float], kept: list[float]) -> dict:
    return {"removed": len(removed), "removed_losses": sum(1 for r in removed if r < -SCRATCH_R),
            "removed_mean_r": _mean(removed), "kept": len(kept), "kept_mean_r": _mean(kept)}


def _feature_value(features: dict, name: str) -> object:
    if name in features:
        return features[name]
    outer, inner = _FEATURES[name][0]
    nested = features.get(outer)
    return nested.get(inner) if isinstance(nested, Mapping) else None


def _feature_bucket(name: str, value: object) -> str:
    _, labels, band = _FEATURES[name]
    x = _fin(value)
    if band is None:                   # a headline count: a whole number of at least 0
        if x is None or x < 0 or x != int(x):
            return _UNKNOWN
        return labels[0] if x == 0 else labels[1] if x <= 2 else labels[2]
    lo, hi, valid_lo, valid_hi = band
    if x is None or not valid_lo <= x <= valid_hi:
        return _UNKNOWN
    return labels[0] if x < lo else labels[2] if x > hi else labels[1]


def _stop_distance(outcome: object, features: dict, plan: Mapping) -> float | None:
    """The base book's stop distance as a fraction of the price. ShadowOutcome has no stop field, so this
    reads, in order: a stop or r_dist on the outcome (should one be added), the base plan's own stop_pct,
    then the setup digest's stop_pct for the base basis (per-basis map, plain number or stop_pct_<basis>)."""
    entry = _pos(_get(outcome, "entry"))
    stop = _pos(_get(outcome, "stop"))
    if entry is not None and stop is not None:
        d = _pos(abs(entry - stop) / entry)
        if d is not None:
            return d
    r_dist = _pos(_get(outcome, "r_dist"))
    if entry is not None and r_dist is not None:
        d = _pos(r_dist / entry)
        if d is not None:
            return d
    own = _pos(plan.get("stop_pct"))
    if own is not None:
        return own
    basis = plan.get("basis") if plan.get("basis") in STOP_BASES else _BASE_BASIS
    by_basis = features.get("stop_pct")
    d = _pos(by_basis.get(basis)) if isinstance(by_basis, Mapping) else _pos(by_basis)
    return d if d is not None else _pos(features.get(f"stop_pct_{basis}"))


def _stop_bucket(d: float | None) -> str:
    if d is None:
        return _UNKNOWN
    for top, label in _STOP_BANDS:
        if d <= top:
            return label
    return _WIDER


def attribution(outcomes: Sequence[ShadowOutcome]) -> dict:
    """What each filter, book, score band, setup kind and observed feature did to the shadow trades, and
    what the base plan's costs were per symbol and stop band. Outcomes without a known R are left out of
    the R tables (a cost needs no result); a book with no verdict on an outcome counts it on neither side."""
    rows = _rows(outcomes)
    known = []
    for o in rows:
        r = _fin(_get(o, "net_r"))
        if r is not None:
            verdicts, features = _get(o, "verdicts"), _get(o, "features")
            known.append((o, r, _codes(_get(o, "blockers")), verdicts if isinstance(verdicts, Mapping) else {},
                          features if isinstance(features, dict) else {}))

    blockers = {}
    for code in sorted({c for _, _, codes, _, _ in known for c in codes}):
        blockers[code] = _split([r for _, r, codes, _, _ in known if code in codes],
                                [r for _, r, codes, _, _ in known if code not in codes])

    books = {}
    names = {b for _, _, _, verdicts, _ in known for b in verdicts if isinstance(b, str) and b}
    for book in _ordered(names, _BOOK_ORDER):
        removed, kept, by_code = [], [], {}
        for _, r, _, verdicts, _ in known:
            v = verdicts.get(book)
            if not isinstance(v, str):
                continue
            if v == "":
                kept.append(r)
            else:
                removed.append(r)
                code = _label(v)
                by_code[code] = by_code.get(code, 0) + 1
        books[_label(book)] = {**_split(removed, kept),
                               "by_code": dict(sorted(by_code.items(), key=lambda kv: (-kv[1], kv[0])))}

    score_buckets = {k: _r_stats([e[1] for e in g])
                     for k, g in _by(known, lambda e: _score_bucket(_get(e[0], "score")), _SCORE_ORDER).items()}
    kinds = {k: _r_stats([e[1] for e in g])
             for k, g in _by(known, lambda e: _label(_get(e[0], "kind")), SETUP_KINDS).items()}
    features = {}
    for name, (_, labels, _) in _FEATURES.items():
        grouped = _by(known, lambda e, name=name: _feature_bucket(name, _feature_value(e[4], name)), labels)
        features[name] = {k: _r_stats([e[1] for e in g]) for k, g in grouped.items()}

    cost_rows = []
    for o in rows:
        feats = _get(o, "features")
        feats = feats if isinstance(feats, dict) else {}
        plans = feats.get("books")
        plan = plans.get("base") if isinstance(plans, Mapping) else None
        if not isinstance(plan, Mapping):
            continue                   # the base plan did not pass: there is no base cost to report
        cost_r = _fin(plan.get("cost_r"))
        if cost_r is None or cost_r < 0:
            continue
        cost_rows.append((_label(_get(o, "symbol")), _stop_bucket(_stop_distance(o, feats, plan)), cost_r))
    costs = {}
    band_order = [label for _, label in _STOP_BANDS] + [_WIDER]
    for symbol, group in _by(cost_rows, lambda c: c[0], SYMBOLS).items():
        costs[symbol] = {band: {"n": len(g), "mean_cost_r": _mean([c[2] for c in g])}
                         for band, g in _by(group, lambda c: c[1], band_order).items()}

    return {"blockers": blockers, "books": books, "score_buckets": score_buckets, "kinds": kinds,
            "features": features, "costs": costs}


# --- compare ---------------------------------------------------------------------------------

def _gap(a: float, b: float) -> float:
    return abs(a - b) if math.isfinite(a) and math.isfinite(b) else _PAIR_WINDOW_S


def _pair(book: list[ClosedTrade], base: list[ClosedTrade]) -> tuple[list[tuple[ClosedTrade, ClosedTrade]],
                                                                       list[ClosedTrade], list[ClosedTrade]]:
    """Match positions on the same trigger id. A trigger id re-arms (trigger_ttl_h, or a 15m close back past
    its level), so a repeated id is matched by the nearest entry time, within one trigger_ttl_h."""
    def index(rows: list[ClosedTrade]) -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        for i, p in enumerate(rows):
            if p.trigger_id:
                out.setdefault(p.trigger_id, []).append(i)
        return out

    in_base, in_book = index(base), index(book)
    used_base: set[int] = set()
    used_book: set[int] = set()
    pairs = []
    for tid in sorted(set(in_base) & set(in_book)):
        candidates = sorted((_gap(base[i].opened_at, book[j].opened_at), i, j)
                            for i in in_base[tid] for j in in_book[tid])
        for gap, i, j in candidates:
            if gap <= _PAIR_WINDOW_S and i not in used_base and j not in used_book:
                used_base.add(i)
                used_book.add(j)
                pairs.append((i, j))
    pairs.sort()
    return ([(book[j], base[i]) for i, j in pairs], [p for i, p in enumerate(base) if i not in used_base],
            [p for j, p in enumerate(book) if j not in used_book])


def _side(rows: list[ClosedTrade], level: float) -> dict:
    rs = [p.r_multiple for p in rows if p.r_multiple is not None]
    return {"n": len(rows), "mean_r": _mean(rs),
            "ci": _bootstrap([(_day(p.opened_at, p.closed_at), p.r_multiple) for p in rows], level, _BOOT_N,
                             _BOOT_SEED)}


def compare(book: Sequence[ClosedTrade], base: Sequence[ClosedTrade], level: float = 0.95) -> dict:
    """A book against base, position by position on the trigger id: the setups both took (book minus base,
    for exit books) and the setups only one of them took (for filter and sizing books). Intervals come
    from the day-block bootstrap and are None below 10 positions or pairs."""
    lvl = _check_level(level)
    pairs, base_only, book_only = _pair(positions_from_pieces(book), positions_from_pieces(base))
    diffs = [(_day(b.opened_at, k.opened_at, b.closed_at, k.closed_at), k.r_multiple - b.r_multiple)
             for k, b in pairs if k.r_multiple is not None and b.r_multiple is not None]
    shared = {"n": len(pairs), "mean_diff_r": _mean([d for _, d in diffs]),
              "mean_diff_usd": _mean([k.net - b.net for k, b in pairs]),
              "ci": _bootstrap(diffs, lvl, _BOOT_N, _BOOT_SEED), "level": lvl}
    return {"shared": shared, "base_only": _side(base_only, lvl), "book_only": _side(book_only, lvl)}


# --- verdict, equity curve, slippage stress --------------------------------------------------

def verdict(summary: dict) -> str:
    """"too early to tell" while there are fewer than 100 positions or 30 losses (section 7), else
    "judged". Missing or damaged counts are treated as too early, never as enough."""
    data = summary if isinstance(summary, Mapping) else {}
    trades, losses = _fin(data.get("trades")), _fin(data.get("losses"))
    if trades is None or losses is None or trades < _JUDGE_TRADES or losses < _JUDGE_LOSSES:
        return "too early to tell"
    return "judged"


def equity_curve(trades: Sequence[ClosedTrade], starting_equity: float) -> list[tuple[float, float]]:
    """(close time, equity) after each finished position, in close-time order. Positions without a known
    close time sort last, so they have no point of their own."""
    start = _check_equity(starting_equity)
    pos = positions_from_pieces(trades)
    return [(p.closed_at, eq) for p, eq in zip(pos, _running(start, [p.net for p in pos]))
            if math.isfinite(p.closed_at)]


def equity_at(ts: float, equity_series: Sequence[tuple[float, float]] | None, trades: Sequence[ClosedTrade],
              starting_equity: float, added: Sequence[tuple[float, float]] = ()) -> tuple[float, float]:
    """(time, equity): what a book stood at at ts. Its last equity sample up to then; without one, its start, the
    results closed and the paper money added (paper.paper_refills) by then."""
    start = _check_equity(starting_equity)
    marks = [mark for mark in _marks(equity_series) if mark[0] <= ts]
    if marks:
        return marks[-1]
    closed = [_money(_get(row, "net")) for row in _rows(trades)
              if (at := _fin(_get(row, "closed_at"))) is not None and at <= ts]
    return ts, math.fsum([start, *closed, *(usd for at, usd in added if at <= ts)])


def by_day(trades: Sequence[ClosedTrade], tz: str, equity_series: Sequence[tuple[float, float]] | None = None,
           added: Sequence[tuple[float, float]] = (), start: tuple[float, float] | None = None) -> list[dict]:
    """One book day by day (midnight to midnight in tz), oldest first: a row for each day on which a position
    closed or the equity was sampled.

    closed, wins and net count finished positions by their closing time, after costs. equity is the day's last
    sample; change is what it moved since the last sample before that day, so open trades count, less the paper
    money added in between (`added`: (time, dollars), paper.paper_refills). The first day moves from `start`
    (equity_at) and samples up to it are left out; without it, from the first sample. Both are None on a day
    without a sample."""
    zone = _zone(tz)
    days: dict[date, dict] = {}

    def row(ts: float) -> dict | None:
        moment = _local(ts, zone)
        if moment is None:
            return None
        return days.setdefault(moment.date(), {"day": moment.date(), "closed": 0, "wins": 0, "net": 0.0,
                                               "equity": None, "change": None})

    for p in positions_from_pieces(trades):
        r = row(p.closed_at)
        if r is not None:
            r["closed"] += 1
            r["wins"] += p.outcome == "win"
            r["net"] += p.net
    before, last = start, {}
    for mark in _marks(equity_series):
        if start is not None and mark[0] <= start[0]:
            continue
        before = before or mark
        r = row(mark[0])
        if r is not None:
            r["equity"] = mark[1]
            last[r["day"]] = mark
    for day in sorted(last):
        ts, equity = last[day]
        paper = math.fsum(usd for at, usd in added if before[0] < at <= ts)
        days[day]["change"] = equity - before[1] - paper
        before = last[day]
    return [days[day] for day in sorted(days)]


def _exit_bps(reason: object, entry_bps: float, stop_bps: float) -> float:
    if isinstance(reason, str):
        if reason in STOP_REASONS:
            return stop_bps
        if reason in ("partial", "take_profit", "liquidation"):
            return 0.0                 # a maker fill at the target, or a liquidation at its price
    return entry_bps                   # a market close (time, event, risk_off, end_of_data, manual, unknown)


def slippage_stress(trades: Sequence[ClosedTrade], costs: dict,
                    mults: Sequence[float] = (1.5, 2.0)) -> dict[float, float]:
    """Net if slippage were mult times the model: net - (mult - 1) x the modelled slippage, so a thin edge
    that one bad fill would erase shows up without a re-run. Each piece pays exit slippage on its qty
    (stop_slippage_bps for a stop reason, entry_slippage_bps for a market close, 0 for a partial, take
    profit or liquidation); the entry slippage counts once per position, on the planned notional the
    broker keeps in meta (the whole quantity times the entry when that is missing or unusable), and
    is none when meta marks a maker entry."""
    if not isinstance(costs, Mapping):
        raise ValueError("costs must be the perps costs settings")
    entry_bps, stop_bps = _fin(costs.get("entry_slippage_bps")), _fin(costs.get("stop_slippage_bps"))
    if entry_bps is None or entry_bps < 0 or stop_bps is None or stop_bps < 0:
        raise ValueError("costs need entry_slippage_bps and stop_slippage_bps as numbers of at least 0")
    factors = []
    for m in _rows(mults):
        v = _fin(m)
        if v is None:
            raise ValueError(f"slippage multiples must be finite numbers, got {m!r}")
        factors.append(v)
    groups = _positions(trades)
    slips = []
    for p, rows in groups:
        if p.meta.get("maker") is not True:
            notional = _pos(p.meta.get("notional"))
            entry_px = _pos(_get(rows[0], "entry"))
            if notional is None and entry_px is not None:
                notional = math.fsum(q for q in (_pos(_get(row, "qty")) for row in rows) if q is not None) * entry_px
            if notional is not None:
                slips.append(notional * entry_bps / 1e4)
        for row in rows:
            q, e = _pos(_get(row, "qty")), _pos(_get(row, "entry"))
            if q is not None and e is not None:
                slips.append(q * e * _exit_bps(_get(row, "reason"), entry_bps, stop_bps) / 1e4)
    net = math.fsum(p.net for p, _ in groups)
    slip = math.fsum(v for v in slips if math.isfinite(v))
    return {m: net - (m - 1.0) * slip for m in factors}
