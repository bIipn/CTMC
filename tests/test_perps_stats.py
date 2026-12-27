"""stats.py: positions, the desk's figures, day-block bootstrap intervals, filter attribution, book
comparison and the slippage stress (docs/PERPS_SPEC.md 6.13 and section 7).

Every row is built by hand: ClosedTrade pieces the way the paper broker writes them (piece 1, 2, ...;
gross - fees - funding = net; r_multiple = net / (r_usd x the closed share); meta carries the WHOLE
position's r_usd and cost_usd) and ShadowOutcome rows the way the shadow run records them. One R is
$10 unless a test says otherwise, so a net of -12.5 is -1.25R; a default piece is 10 units at 100
(notional $1,000). Times start at T0 = 2026-01-01 00:00 UTC; the local-time tests use
America/Los_Angeles across the 2026 DST changes (2026-03-08 and 2026-11-01). stats.py is pure: no
file, clock or network is touched here.
"""
from __future__ import annotations

import ast
import dataclasses
import math
import random
import statistics
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from pytest import approx

from ctmc.perps import stats
from ctmc.perps.config import PERPS_DEFAULTS, perps_section_config
from ctmc.perps.models import SCRATCH_R, STOP_REASONS, ClosedTrade, ShadowOutcome, sign
from ctmc.perps.stats import (EXIT_BOOKS, attribution, bootstrap_ci, by_day, compare, equity_at, equity_curve,
                              positions_from_pieces, slippage_stress, summarize, verdict)

T0 = 1767225600                       # 2026-01-01 00:00 UTC, a Thursday
H = 3600
DAY = 86400
TZ = "America/Los_Angeles"
R_USD = 10.0
COSTS = perps_section_config({})["costs"]     # entry slippage 2 bps, stop slippage 5 bps
RS12 = [0.5, -1.0, 2.0, -0.3, 1.1, -1.0, 0.2, 0.8, -0.6, 1.4, -1.2, 0.9]

SPEC_KEYS = {
    "trades", "wins", "losses", "scratches", "win_rate", "net", "gross", "fees", "funding", "avg_win", "avg_loss",
    "profit_factor", "expectancy", "expectancy_r", "expectancy_r_se", "expectancy_r_ci", "max_drawdown",
    "max_drawdown_pct", "drawdown_basis", "best", "worst", "worst_r", "n_worse_1_25r", "longest_losing_streak",
    "avg_hold_h", "liquidations", "cost_r", "gross_bps", "cost_bps", "by_reason", "by_symbol", "by_side", "by_kind",
    "by_hour", "by_weekday", "weekend", "by_score_bucket", "post_exit_mfe_r", "viable", "concentration",
    "concentrated", "verdict"}


# --- builders --------------------------------------------------------------------------------

def utc(*parts) -> float:
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


def piece(pid: str = "p1", n: int = 1, *, net: float = 10.0, reason: str = "stop_trail", r: float | None = None,
          r_usd: float | None = R_USD, share: float = 1.0, cost_usd: float | None = 2.0, partial: bool = False,
          symbol: str = "BTC", side: str = "long", kind: str = "breakout", score: float = 65.0,
          trigger_id: str | None = None, opened_at: float = T0, closed_at: float | None = None,
          entry: float = 100.0, qty: float = 10.0, fees: float = 1.0, funding: float = 0.0, margin: float = 100.0,
          exit_px: float | None = None, meta: dict | None = None) -> ClosedTrade:
    """One closed piece (n = 1, 2, ...; 0 = a combined row), closed an hour after the fill by default."""
    if r is None and r_usd:
        r = net / (r_usd * share)
    m: dict = {}
    if r_usd is not None:
        m["r_usd"] = r_usd
    if cost_usd is not None:
        m["cost_usd"] = cost_usd
    m.update(meta or {})
    gross = net + fees + funding
    if exit_px is None:
        exit_px = entry + sign(side) * gross / qty if qty else entry
    return ClosedTrade(id=pid, variant="base", symbol=symbol, side=side, opened_at=opened_at,
                       closed_at=opened_at + H if closed_at is None else closed_at, entry=entry, exit=exit_px,
                       qty=qty, leverage=10.0, margin=margin, gross=gross, fees=fees, funding=funding, net=net,
                       r_multiple=r, reason=reason, score=score, kind=kind, partial=partial, piece=n,
                       trigger_id=f"{symbol}:{side}:{kind}:{pid}" if trigger_id is None else trigger_id, meta=m)


def scaled(pid: str = "s1", *, opened_at: float = T0) -> tuple[ClosedTrade, ClosedTrade]:
    """A `scale` position, 10 SOL long at 100: half off at the 104 target (maker partial), the rest
    stopped on the trail at 102. Whole position: gross 30, fees 1.355, funding 0.4, net 28.245."""
    p1 = piece(pid, 1, net=19.2, reason="partial", partial=True, share=0.5, qty=5.0, fees=0.6, funding=0.2,
               opened_at=opened_at, closed_at=opened_at + 2 * H, exit_px=104.0, margin=50.0, cost_usd=3.2,
               symbol="SOL")
    p2 = piece(pid, 2, net=9.045, reason="stop_trail", share=0.5, qty=5.0, fees=0.755, funding=0.2,
               opened_at=opened_at, closed_at=opened_at + 5 * H, exit_px=102.0, margin=50.0, cost_usd=3.2,
               symbol="SOL", meta={"post_exit_mfe_r": 0.8})
    return p1, p2


def daily(rs: list[float], *, prefix: str = "d", start: float = T0) -> list[ClosedTrade]:
    """One position per UTC day with the given R values (net = 10 x R)."""
    return [piece(f"{prefix}{i}", net=r * R_USD, opened_at=start + i * DAY + 3 * H) for i, r in enumerate(rs)]


def tp(tid: str, net: float, *, day: int = 0) -> ClosedTrade:
    """A one-piece position on trigger id `tid`, filled at 01:00 UTC on day `day`."""
    return piece(f"{tid}@{day}", net=net, trigger_id=tid, opened_at=T0 + day * DAY + H)


def so(tid: str, net_r: float | None, *, blockers=(), verdicts: dict | None = None, score: float | None = 65.0,
       kind: str = "breakout", symbol: str = "BTC", features: dict | None = None,
       entry: float = 100.0) -> ShadowOutcome:
    return ShadowOutcome(trigger_id=tid, symbol=symbol, side="long", kind=kind, ts=T0, score=score,
                         opened_at=T0 + 60, closed_at=T0 + H, entry=entry, exit=entry, net_r=net_r,
                         reason="stop_initial", blockers=list(blockers), verdicts=dict(verdicts or {}),
                         features=dict(features or {}))


# --- positions_from_pieces -------------------------------------------------------------------

def test_pieces_combine_into_one_position_row():
    [p] = positions_from_pieces(list(scaled()))
    assert (p.id, p.piece, p.partial) == ("s1", 0, False)
    assert p.gross == approx(30.0) and p.fees == approx(1.355) and p.funding == approx(0.4)
    assert p.net == approx(28.245)
    assert p.r_multiple == approx(28.245 / R_USD)          # net over the WHOLE position's r_usd
    assert (p.opened_at, p.closed_at, p.reason) == (T0, T0 + 5 * H, "stop_trail")
    assert p.qty == approx(10.0) and p.margin == approx(100.0)
    assert p.exit == approx(103.0)                         # the quantity-weighted exit
    assert p.meta["r_usd"] == R_USD and p.meta["cost_usd"] == 3.2 and p.meta["pieces"] == 2
    assert p.meta["post_exit_mfe_r"] == 0.8                # the stop-out's note survives the combination
    assert (p.symbol, p.side, p.kind, p.score) == ("SOL", "long", "breakout", 65.0)
    assert p.trigger_id == "SOL:long:breakout:s1"
    assert p.outcome == "win"


def test_pieces_combine_by_piece_number_with_the_earliest_open_and_latest_close():
    p1, p2 = scaled()
    assert positions_from_pieces([p2, p1]) == positions_from_pieces([p1, p2])
    p1.opened_at = T0 - 60                                  # a restored row a minute off: the earliest wins
    [p] = positions_from_pieces([p2, p1])
    assert (p.opened_at, p.closed_at, p.reason) == (T0 - 60, T0 + 5 * H, "stop_trail")


def test_missing_r_usd_leaves_r_unknown_and_the_outcome_by_net():
    rows = positions_from_pieces([piece("a", net=-4.0, r_usd=None), piece("b", net=3.0, r_usd=None, opened_at=T0 + H)])
    assert [p.r_multiple for p in rows] == [None, None]
    assert [p.outcome for p in rows] == ["loss", "win"]
    assert all("r_usd" not in p.meta for p in rows)


@pytest.mark.parametrize("bad", [0, -5.0, "15", float("nan"), float("inf"), True, None])
def test_an_unusable_r_usd_is_unknown_never_a_crash(bad):
    [p] = positions_from_pieces([piece("a", net=-4.0, r_usd=None, meta={"r_usd": bad})])
    assert p.r_multiple is None and p.outcome == "loss"


def test_a_position_still_open_after_a_partial_is_left_out():
    p1, _ = scaled()
    assert [p.id for p in positions_from_pieces([p1, piece("done", opened_at=T0 + DAY)])] == ["done"]


def test_combined_rows_pass_through_unchanged():
    once = positions_from_pieces([*scaled(), piece("x", net=-10.0, opened_at=T0 + DAY)])
    assert positions_from_pieces(once) == once


def test_a_combined_row_without_r_usd_keeps_its_own_r():
    [p] = positions_from_pieces([piece("w", 0, net=-7.0, r=-0.7, r_usd=None)])
    assert p.r_multiple == -0.7 and p.piece == 0


def test_a_repeated_piece_counts_once():
    p1, p2 = scaled()
    [p] = positions_from_pieces([p1, p2, p2, p1])
    assert p.net == approx(28.245) and p.meta["pieces"] == 2


def test_a_combined_row_wins_over_pieces_of_the_same_position():
    p1, p2 = scaled()
    [whole] = positions_from_pieces([p1, p2])
    assert positions_from_pieces([p1, whole, p2]) == [whole]


def test_positions_come_in_close_time_order():
    a = piece("a", opened_at=T0, closed_at=T0 + 5 * H)
    b = piece("b", opened_at=T0 + H, closed_at=T0 + 2 * H)
    c = piece("c", opened_at=T0 + 2 * H, closed_at=T0 + 3 * H)
    assert [p.id for p in positions_from_pieces([a, b, c])] == ["b", "c", "a"]
    assert positions_from_pieces([]) == []


def test_damaged_rows_never_crash():
    odd = ClosedTrade(id="c", variant="base", symbol=None, side=None, opened_at=None, closed_at=None, entry=None,
                      exit=None, qty=None, leverage=None, margin=None, gross=None, fees=None, funding=None, net=None,
                      r_multiple=None, reason=None, meta="junk")
    rows = [piece("a", net=float("nan")), piece("b", opened_at=T0 + DAY), odd, SimpleNamespace(id="d")]
    rows[1].meta = None
    out = positions_from_pieces(rows)
    assert [p.id for p in out] == ["a", "b", "c", "d"]
    assert out[0].net == 0.0                               # a damaged money field counts as 0, never NaN
    s = summarize(rows, 1000.0, TZ)
    assert s["trades"] == 4 and s["net"] == approx(10.0)
    attribution(rows)                                      # wrong row type: still no exception
    compare(rows, rows)
    slippage_stress(rows, COSTS)
    equity_curve(rows, 1000.0)


def test_absurd_magnitudes_count_as_damaged_never_a_crash():
    # Finite but impossible numbers (no price, size, amount, R or timestamp comes near 1e15) would overflow
    # a sum (math.fsum raises on it), so they count as damaged, like NaN: money 0.0 and R unknown, while
    # the sane rows keep their figures.
    h1 = piece("h", 1, net=1e308, reason="partial", partial=True, share=0.5, qty=5.0)
    h2 = piece("h", 2, net=1e308, share=0.5, qty=5.0)
    for row in (h1, h2):
        row.gross = row.fees = row.funding = row.margin = 1e308
    ok = piece("ok", net=5.0, opened_at=T0 + DAY)
    rows = [h1, h2, ok, piece("m", net=-1e308, r_usd=1.0, opened_at=T0 + 2 * DAY),
            piece("r", 0, net=1.0, r=1e308, r_usd=None, opened_at=T0 + 3 * DAY)]
    out = positions_from_pieces(rows)
    assert [p.id for p in out] == ["h", "ok", "m", "r"]
    assert (out[0].net, out[0].gross, out[0].fees, out[0].funding, out[0].margin) == (0.0, 0.0, 0.0, 0.0, 0.0)
    assert [p.r_multiple for p in out] == [None, approx(0.5), None, None]
    s = summarize(rows, 1000.0, TZ, equity_series=[(T0, 1e308), (T0 + H, -1e308), (T0 + 2 * H, 1000.0)])
    assert s["trades"] == 4 and s["net"] == approx(6.0) and s["expectancy_r"] == approx(0.5)
    assert all(math.isfinite(s[k]) for k in ("gross", "fees", "funding"))
    assert (s["max_drawdown"], s["drawdown_basis"]) == (0.0, "equity")      # the impossible marks are skipped
    assert s["by_reason"]["stop_trail"]["avg_r"] == approx(0.5)
    many = daily(RS12) + rows
    assert bootstrap_ci(many) == bootstrap_ci(daily(RS12) + [ok])
    assert summarize(many, 1000.0, TZ)["expectancy_r_ci"] == bootstrap_ci(many)
    assert [eq for _, eq in equity_curve(rows, 1000.0)] == [approx(1000.0), approx(1005.0), approx(1005.0),
                                                           approx(1006.0)]
    assert compare(rows, rows)["shared"]["n"] == 4
    # entry 2 bps on each whole position; exits: the partial 0, the stop on 500 at 5 bps, three stops on 1,000
    slip = 4 * 1000 * 2 / 1e4 + 500 * 5 / 1e4 + 3 * 1000 * 5 / 1e4
    assert slippage_stress(rows, COSTS) == {1.5: approx(6.0 - 0.5 * slip), 2.0: approx(6.0 - slip)}


def test_tiny_divisors_never_put_an_infinite_figure_in_the_summary():
    # Dust (a notional of 1e-300, an r_usd of 1e-300) would turn a few dollars into an infinite share of
    # notional or an absurd R; such a quotient is damaged and left out instead of raising or reading inf.
    dust = [piece("u", net=3.0, qty=1e-150, entry=1e-150, r_usd=1e-300),
            piece("v", net=-3.0, qty=1e-150, entry=1e-150, r_usd=1e-300, opened_at=T0 + DAY)]
    sane = piece("ok", net=3.0, cost_usd=1.5, opened_at=T0 + 2 * DAY)        # 40 bps gross, 15 bps cost, +0.3R
    s = summarize([*dust, sane], 1000.0, TZ)
    assert s["trades"] == 3 and s["net"] == approx(3.0)
    assert s["gross_bps"] == approx(40.0) and s["cost_bps"] == approx(15.0) and s["viable"] is True
    assert s["cost_r"] == approx(0.15) and s["expectancy_r"] == approx(0.3) and s["worst_r"] == approx(0.3)
    assert s["by_reason"]["stop_trail"]["avg_r"] == approx(0.3)


def test_attribution_leaves_absurd_values_out():
    rows = [so("a", 1e308), so("b", 1e308), so("c", 1.0, features={"books": {"base": {"cost_r": 1e308}}}),
            so("d", -1.0, features={"books": {"base": {"cost_r": 1e308}}, "news_count_1h": 1e300})]
    a = attribution(rows)
    assert a["kinds"] == {"breakout": {"n": 2, "mean_r": approx(0.0)}}
    assert a["costs"] == {}
    assert a["features"]["news_count_1h"] == {"unknown": {"n": 2, "mean_r": approx(0.0)}}


# --- outcomes ----------------------------------------------------------------------------------

@pytest.mark.parametrize("r,expected", [(SCRATCH_R, "scratches"), (-SCRATCH_R, "scratches"), (0.0, "scratches"),
                                        (0.0501, "wins"), (-0.0501, "losses")])
def test_win_loss_and_scratch_come_from_closed_trade_outcome(r, expected):
    s = summarize([piece("a", net=r * R_USD)], 1000.0, TZ)
    assert {k: s[k] for k in ("wins", "losses", "scratches")} == {k: int(k == expected)
                                                                  for k in ("wins", "losses", "scratches")}


# --- summarize -------------------------------------------------------------------------------

def test_summarize_empty_gives_zeros_and_none_ratios():
    s = summarize([], 1000.0, TZ)
    assert SPEC_KEYS <= set(s)
    for k in ("trades", "wins", "losses", "scratches", "n_worse_1_25r", "longest_losing_streak", "liquidations"):
        assert s[k] == 0, k
    for k in ("net", "gross", "fees", "funding", "max_drawdown", "max_drawdown_pct"):
        assert s[k] == 0.0, k
    for k in ("win_rate", "avg_win", "avg_loss", "profit_factor", "expectancy", "expectancy_r", "expectancy_r_se",
              "expectancy_r_ci", "best", "worst", "worst_r", "avg_hold_h", "cost_r", "gross_bps", "cost_bps",
              "post_exit_mfe_r", "viable", "concentration", "concentrated"):
        assert s[k] is None, k
    for k in ("by_reason", "by_symbol", "by_side", "by_kind", "by_hour", "by_weekday", "weekend", "by_score_bucket"):
        assert s[k] == {}, k
    assert s["drawdown_basis"] == "closed" and s["verdict"] == "too early to tell"


def mixed() -> list[ClosedTrade]:
    """Seven one-piece positions, 10 hours apart, in close order: W L S L S L W (R +2, -1, +0.04, -1.25,
    -0.05, -1.3, +1.5). Fees $1 each, so gross = net + 1."""
    spec = [("w1", 20.0, "stop_trail", "BTC", "long", 2.0), ("l1", -10.0, "stop_initial", "ETH", "long", 1.0),
            ("s1", 0.4, "stop_breakeven", "SOL", "short", 3.0), ("l2", -12.5, "stop_initial", "BTC", "short", 0.5),
            ("s2", -0.5, "time", "BTC", "long", 4.0), ("l3", -13.0, "stop_initial", "SOL", "long", 1.0),
            ("w2", 15.0, "time", "ETH", "short", 4.0)]
    return [piece(pid, net=net, reason=reason, symbol=sym, side=side, opened_at=T0 + i * 10 * H,
                  closed_at=T0 + i * 10 * H + hold * H)
            for i, (pid, net, reason, sym, side, hold) in enumerate(spec)]


def test_summarize_counts_money_and_r():
    s = summarize(mixed(), 1000.0, TZ)
    rs = [2.0, -1.0, 0.04, -1.25, -0.05, -1.3, 1.5]
    assert (s["trades"], s["wins"], s["losses"], s["scratches"]) == (7, 2, 3, 2)
    assert s["win_rate"] == approx(0.4)                    # scratches count for neither side
    assert s["net"] == approx(-0.6) and s["gross"] == approx(6.4) and s["fees"] == approx(7.0) and s["funding"] == 0.0
    assert s["avg_win"] == approx(17.5) and s["avg_loss"] == approx(-35.5 / 3)
    assert s["profit_factor"] == approx(35.0 / 35.5)
    assert s["expectancy"] == approx(-0.6 / 7)
    assert s["expectancy_r"] == approx(sum(rs) / 7)
    assert s["expectancy_r_se"] == approx(statistics.stdev(rs) / 7 ** 0.5)
    assert s["expectancy_r_ci"] is None                    # below 10 positions
    assert (s["best"], s["worst"]) == (approx(20.0), approx(-13.0)) and s["worst_r"] == approx(-1.3)
    assert s["n_worse_1_25r"] == 1                         # -1.3R counts; exactly -1.25R does not
    assert s["longest_losing_streak"] == 3                 # scratches neither extend nor break a streak
    assert s["avg_hold_h"] == approx(15.5 / 7)
    assert s["liquidations"] == 0
    assert s["cost_r"] == approx(0.2)                      # $2 of modelled costs per $10 R
    assert s["gross_bps"] == approx(64.0 / 7) and s["cost_bps"] == approx(20.0) and s["viable"] is False
    assert s["max_drawdown"] == approx(35.6) and s["max_drawdown_pct"] == approx(35.6 / 1020.0 * 100)
    assert s["verdict"] == "too early to tell" == verdict(s)


def test_summarize_groups():
    s = summarize(mixed(), 1000.0, TZ)
    assert s["by_symbol"] == {"BTC": {"n": 3, "net": approx(7.0), "avg_r": approx(0.7 / 3)},
                              "ETH": {"n": 2, "net": approx(5.0), "avg_r": approx(0.25)},
                              "SOL": {"n": 2, "net": approx(-12.6), "avg_r": approx(-0.63)}}
    assert list(s["by_symbol"]) == ["BTC", "ETH", "SOL"]
    assert {k: (g["n"], g["net"]) for k, g in s["by_side"].items()} == {"long": (4, approx(-3.5)),
                                                                         "short": (3, approx(2.9))}
    assert list(s["by_reason"]) == ["stop_initial", "stop_breakeven", "stop_trail", "time"]
    assert s["by_reason"]["stop_initial"] == {"n": 3, "net": approx(-35.5), "avg_r": approx(-3.55 / 3)}
    assert s["by_reason"]["time"] == {"n": 2, "net": approx(14.5), "avg_r": approx(0.725)}
    assert s["by_kind"] == {"breakout": {"n": 7, "net": approx(-0.6), "avg_r": approx(-0.06 / 7)}}
    assert s["concentration"] == {"symbol": "BTC", "share": approx(7.0 / 12.0)} and s["concentrated"] is False


def test_by_reason_counts_each_piece_under_its_own_code():
    rows = [*scaled(), piece("t", net=-2.0, reason="time", opened_at=T0 + DAY),
            piece("e", net=3.0, reason="end_of_data", opened_at=T0 + 2 * DAY)]
    s = summarize(rows, 1000.0, TZ)
    assert s["trades"] == 3                                # a position, not a piece, is a trade
    br = s["by_reason"]
    assert list(br) == ["stop_trail", "partial", "time", "end_of_data"]   # end_of_data apart from time
    assert br["partial"] == {"n": 1, "net": approx(19.2), "avg_r": approx(3.84)}
    assert br["stop_trail"] == {"n": 1, "net": approx(9.045), "avg_r": approx(1.809)}
    assert br["time"]["net"] == approx(-2.0) and br["end_of_data"]["net"] == approx(3.0)


def test_a_liquidation_is_counted_and_far_worse_than_1_25r():
    liq = piece("liq", net=-101.0, reason="liquidation", r_usd=15.0, qty=20.0)     # gross = -margin
    s = summarize([liq, piece("ok", net=5.0, opened_at=T0 + DAY)], 1000.0, TZ)
    assert s["liquidations"] == 1 and s["n_worse_1_25r"] == 1 and s["losses"] == 1
    assert s["worst_r"] == approx(-101.0 / 15.0)
    assert s["by_reason"]["liquidation"] == {"n": 1, "net": approx(-101.0), "avg_r": approx(-101.0 / 15.0)}
    assert s["post_exit_mfe_r"] is None                    # not a stop-out


def test_profit_factor_is_zero_when_every_trade_lost_and_none_without_losses():
    lost = summarize([piece("a", net=-10.0), piece("b", net=-5.0, opened_at=T0 + DAY)], 1000.0, TZ)
    assert (lost["wins"], lost["losses"]) == (0, 2)
    assert lost["profit_factor"] == 0.0                    # no profit over $15 of losses (None only without losses)
    assert lost["win_rate"] == 0.0 and lost["avg_win"] is None and lost["avg_loss"] == approx(-7.5)
    assert lost["concentration"] is None and lost["concentrated"] is None
    won = summarize([piece("a", net=10.0), piece("b", net=5.0, opened_at=T0 + DAY)], 1000.0, TZ)
    assert won["profit_factor"] is None and won["avg_loss"] is None and won["win_rate"] == 1.0
    scratch = summarize([piece("a", net=0.2)], 1000.0, TZ)
    assert scratch["win_rate"] is None and scratch["profit_factor"] is None


def test_by_hour_is_the_local_entry_hour_across_both_dst_changes():
    entries = [utc(2026, 3, 7, 9, 30),     # 01:30 PST
               utc(2026, 3, 8, 9, 30),     # 01:30 PST, half an hour before the clocks jump
               utc(2026, 3, 8, 10, 30),    # 03:30 PDT (there is no 02:xx that night)
               utc(2026, 3, 9, 9, 30),     # 02:30 PDT: the same UTC time, a different local hour
               utc(2026, 11, 1, 8, 30),    # 01:30 PDT
               utc(2026, 11, 1, 9, 30),    # 01:30 PST: the hour that happens twice
               utc(2026, 11, 1, 10, 30)]   # 02:30 PST
    rows = [piece(f"h{i}", net=1.0, opened_at=ts) for i, ts in enumerate(entries)]
    local = summarize(rows, 1000.0, TZ)["by_hour"]
    assert {h: g["n"] for h, g in local.items()} == {1: 4, 2: 2, 3: 1} and list(local) == [1, 2, 3]
    assert {h: g["n"] for h, g in summarize(rows, 1000.0, "UTC")["by_hour"].items()} == {8: 1, 9: 4, 10: 2}


def test_weekend_and_weekday_follow_the_local_date_at_midnight():
    rows = [piece("fri", net=1.0, opened_at=utc(2026, 1, 3, 7, 59, 59)),   # Fri 23:59:59 PST (Saturday in UTC)
            piece("sat", net=2.0, opened_at=utc(2026, 1, 3, 8, 0, 0)),     # Sat 00:00:00 PST
            piece("sun", net=4.0, opened_at=utc(2026, 3, 9, 6, 59, 59)),   # Sun 23:59:59 PDT, the day the clocks jumped
            piece("mon", net=8.0, opened_at=utc(2026, 3, 9, 7, 0, 0))]     # Mon 00:00:00 PDT (Sunday at a fixed -8 h)
    s = summarize(rows, 1000.0, TZ)
    assert {k: (g["n"], g["net"]) for k, g in s["weekend"].items()} == {"weekday": (2, 9.0), "weekend": (2, 6.0)}
    assert list(s["weekend"]) == ["weekday", "weekend"]
    assert {d: g["n"] for d, g in s["by_weekday"].items()} == {0: 1, 4: 1, 5: 1, 6: 1}   # 0 = Monday


def test_score_buckets_are_ten_points_wide():
    scores = [59.9, 60.0, 69.95, 100.0, 0.0, -1.0, 100.5, float("nan")]
    rows = [piece(f"s{i}", score=sc, opened_at=T0 + i * DAY) for i, sc in enumerate(scores)]
    buckets = summarize(rows, 1000.0, TZ)["by_score_bucket"]
    assert {k: g["n"] for k, g in buckets.items()} == {"0-10": 1, "50-60": 1, "60-70": 2, "90-100": 1, "unknown": 3}
    assert list(buckets) == ["0-10", "50-60", "60-70", "90-100", "unknown"]


def test_post_exit_mfe_r_is_the_median_over_stop_outs_that_have_it():
    def stopped(pid: str, reason: str, mfe, day: int) -> ClosedTrade:
        return piece(pid, net=-10.0, reason=reason, opened_at=T0 + day * DAY,
                     meta={} if mfe is None else {"post_exit_mfe_r": mfe})
    rows = [stopped("a", "stop_initial", 0.5, 0), stopped("b", "stop_trail", 1.5, 1),
            stopped("c", "trend_flip", 3.0, 2), stopped("d", "stop_breakeven", None, 3),
            stopped("e", "time", 9.0, 4), stopped("f", "liquidation", 7.0, 5),
            stopped("g", "stop_initial", float("nan"), 6)]
    assert summarize(rows, 1000.0, TZ)["post_exit_mfe_r"] == 1.5
    rows.append(stopped("h", "stop_breakeven", 2.0, 7))
    assert summarize(rows, 1000.0, TZ)["post_exit_mfe_r"] == approx(1.75)
    assert summarize(rows[3:6], 1000.0, TZ)["post_exit_mfe_r"] is None
    assert summarize(list(scaled()), 1000.0, TZ)["post_exit_mfe_r"] == 0.8     # the trail stop of a scaled position


def test_cost_r_is_the_mean_cost_over_r_from_meta():
    rows = [piece("a", cost_usd=2.0), piece("b", cost_usd=3.0, opened_at=T0 + DAY),
            piece("c", cost_usd=None, opened_at=T0 + 2 * DAY), piece("d", r_usd=None, opened_at=T0 + 3 * DAY)]
    assert summarize(rows, 1000.0, TZ)["cost_r"] == approx(0.25)
    assert summarize(rows[2:], 1000.0, TZ)["cost_r"] is None


def test_gross_and_cost_bps_are_per_position_shares_of_notional():
    a = piece("a", net=3.0, cost_usd=1.5)                                   # notional 1,000: 40 bps gross, 15 bps cost
    b = piece("b", net=1.0, cost_usd=2.5, qty=1.0, opened_at=T0 + DAY, meta={"notional": 2000.0})   # 10 and 12.5 bps
    s = summarize([a, b], 1000.0, TZ)
    assert s["gross_bps"] == approx(25.0) and s["cost_bps"] == approx(13.75)
    assert s["viable"] is False                                             # 25 < 2 x 13.75


def test_viable_needs_gross_at_least_twice_the_costs():
    assert summarize([piece("a", net=2.0, cost_usd=1.5)], 1000.0, TZ)["viable"] is True     # 30 bps = 2 x 15 bps
    assert summarize([piece("a", net=1.99, cost_usd=1.5)], 1000.0, TZ)["viable"] is False   # 29.9 bps
    assert summarize([piece("a", cost_usd=None)], 1000.0, TZ)["viable"] is None             # costs unknown
    assert summarize([], 1000.0, TZ)["viable"] is None


def test_concentration_with_one_profitable_symbol():
    s = summarize([piece("a", net=10.0), piece("b", net=-5.0, symbol="ETH", opened_at=T0 + DAY)], 1000.0, TZ)
    assert s["concentration"] == {"symbol": "BTC", "share": 1.0} and s["concentrated"] is True


def test_concentration_is_none_when_no_symbol_made_money():
    s = summarize([piece("a", net=-1.0), piece("b", net=-2.0, symbol="ETH", opened_at=T0 + DAY)], 1000.0, TZ)
    assert s["concentration"] is None and s["concentrated"] is None


def test_concentration_with_several_profitable_symbols():
    rows = [piece("a", net=10.0), piece("b", net=-4.0, opened_at=T0 + DAY),           # BTC +6
            piece("c", net=4.0, symbol="ETH", opened_at=T0 + 2 * DAY),
            piece("d", net=-100.0, symbol="SOL", opened_at=T0 + 3 * DAY)]           # a losing symbol takes no share
    s = summarize(rows, 1000.0, TZ)
    assert s["concentration"] == {"symbol": "BTC", "share": approx(0.6)}
    assert s["concentrated"] is False                                                # exactly 60% is not over it
    rows[2] = piece("c", net=3.8, symbol="ETH", opened_at=T0 + 2 * DAY)              # 6 of 9.8
    assert summarize(rows, 1000.0, TZ)["concentrated"] is True
    tie = summarize([piece("a", net=5.0, symbol="ETH"), piece("b", net=5.0, opened_at=T0 + DAY)], 1000.0, TZ)
    assert tie["concentration"] == {"symbol": "BTC", "share": 0.5}                   # a tie goes to the first name


def test_drawdown_from_closed_trades_starts_at_the_starting_equity():
    rows = [piece(f"d{i}", net=n, opened_at=T0 + i * DAY) for i, n in enumerate([-10.0, 30.0, -25.0, 5.0])]
    s = summarize(rows, 1000.0, TZ)
    assert s["drawdown_basis"] == "closed"
    assert s["max_drawdown"] == approx(25.0) and s["max_drawdown_pct"] == approx(25.0 / 1020.0 * 100)
    first = summarize(rows[:1], 1000.0, TZ)
    assert first["max_drawdown"] == approx(10.0) and first["max_drawdown_pct"] == approx(1.0)


def test_drawdown_from_the_equity_series_when_given():
    series = [(T0 + 3 * H, 980.0), (T0, 1000.0), (T0 + 2 * H, 1040.0), (T0 + 4 * H, 1010.0),
              (T0 + 5 * H, float("nan"))]
    s = summarize([piece("a", net=5.0)], 1000.0, TZ, equity_series=series)
    assert s["drawdown_basis"] == "equity"
    assert s["max_drawdown"] == approx(60.0) and s["max_drawdown_pct"] == approx(60.0 / 1040.0 * 100)
    assert summarize([piece("a", net=-5.0)], 1000.0, TZ, equity_series=[])["drawdown_basis"] == "closed"


def test_a_dust_equity_peak_leaves_the_drawdown_percent_unknown_not_infinite():
    # 5 dollars over a peak of 1e-310 is no percentage at all (it overflows to inf): unknown, like no peak.
    s = summarize([], 1000.0, TZ, equity_series=[(T0, 1e-310), (T0 + H, -5.0)])
    assert s["max_drawdown"] == approx(5.0) and s["max_drawdown_pct"] is None
    s = summarize([], 1000.0, TZ, equity_series=[(T0, 0.0), (T0 + H, 1e-160), (T0 + 2 * H, -1.0)])
    assert s["max_drawdown"] == approx(1.0) and s["max_drawdown_pct"] is None


@pytest.mark.parametrize("trades,losses,expected", [(99, 30, "too early to tell"), (100, 29, "too early to tell"),
                                                    (100, 30, "judged"), (250, 80, "judged")])
def test_verdict_thresholds(trades, losses, expected):
    assert verdict({"trades": trades, "losses": losses}) == expected


def test_verdict_with_missing_counts_is_too_early():
    assert verdict({}) == "too early to tell"
    assert verdict({"trades": None, "losses": "30"}) == "too early to tell"


def test_summarize_judges_a_book_with_enough_positions_and_losses():
    rows = [piece(f"j{i}", net=10.0 if i % 10 < 7 else -10.0, opened_at=T0 + i * DAY) for i in range(100)]
    s = summarize(rows, 1000.0, TZ)
    assert (s["trades"], s["losses"], s["verdict"]) == (100, 30, "judged")


def test_summary_interval_is_the_day_block_bootstrap():
    rows = daily(RS12)
    s = summarize(rows, 1000.0, TZ)
    assert s["expectancy_r_ci"] is not None and s["expectancy_r_ci"] == bootstrap_ci(rows)
    lo, hi = s["expectancy_r_ci"]
    assert lo <= s["expectancy_r"] <= hi
    assert summarize(rows[:9], 1000.0, TZ)["expectancy_r_ci"] is None


def test_summarize_rejects_a_bad_time_zone_or_starting_equity():
    with pytest.raises(ValueError):
        summarize([], 1000.0, "Mars/Olympus_Mons")
    with pytest.raises(ValueError):
        summarize([], float("nan"), TZ)


def test_summarize_does_not_depend_on_row_order():
    rows = [*scaled("sc"), *mixed(), *daily(RS12, prefix="x")]
    shuffled = rows[:]
    random.Random(3).shuffle(shuffled)
    assert summarize(shuffled, 1000.0, TZ) == summarize(rows, 1000.0, TZ)


# --- bootstrap_ci ----------------------------------------------------------------------------

def test_bootstrap_needs_ten_positions():
    assert bootstrap_ci(daily(RS12[:9])) is None
    ci = bootstrap_ci(daily(RS12[:10]))
    assert ci is not None and ci[0] <= ci[1]


def test_bootstrap_is_deterministic_and_order_free():
    rows = daily(RS12)
    ci = bootstrap_ci(rows)
    assert bootstrap_ci(rows) == ci == bootstrap_ci(rows[::-1]) == bootstrap_ci(rows, 0.95, 2000, 7)
    assert len({bootstrap_ci(rows, seed=s) for s in range(7, 13)}) > 1     # the seed is what fixes the draw


def test_bootstrap_resamples_whole_utc_days():
    # Nine +1R positions late on one UTC day and one -1R position just after UTC midnight, the same
    # Pacific day. Drawing two whole UTC days, a resample is AA (+1), AB or BA (+0.8) or BB (-1), and
    # AA and BB each come a quarter of the time, so the 95% interval runs from -1 to +1. Resampling
    # single positions would give about (+0.6, +1); a single local-day block could not be resampled.
    rows = [piece(f"a{i}", net=10.0, opened_at=utc(2026, 1, 1, 23, 0) + i) for i in range(9)]
    rows.append(piece("b", net=-10.0, opened_at=utc(2026, 1, 2, 0, 30)))
    assert bootstrap_ci(rows) == (-1.0, 1.0)


def test_bootstrap_on_a_single_day_has_no_interval():
    rows = [piece(f"a{i}", net=float(i - 5), opened_at=T0 + i * 60) for i in range(12)]
    assert bootstrap_ci(rows) is None                       # no second day to resample: n/a, not a zero-width interval


def test_bootstrap_counts_positions_not_pieces():
    nine = [p for i in range(9) for p in scaled(f"s{i}", opened_at=T0 + i * DAY)]     # 18 pieces
    assert bootstrap_ci(nine) is None
    ten = [p for i in range(10) for p in scaled(f"s{i}", opened_at=T0 + i * DAY)]
    assert bootstrap_ci(ten) == (approx(2.8245), approx(2.8245))


def test_bootstrap_ignores_positions_without_r():
    rows = daily(RS12[:9]) + [piece("x", net=5.0, r_usd=None, opened_at=T0 + 20 * DAY)]
    assert bootstrap_ci(rows) is None


def test_bootstrap_level_sets_the_width():
    rows = daily(RS12 * 2)
    lo50, hi50 = bootstrap_ci(rows, level=0.5)
    lo99, hi99 = bootstrap_ci(rows, level=0.99)
    assert lo99 <= lo50 <= hi50 <= hi99 and hi99 - lo99 > hi50 - lo50


@pytest.mark.parametrize("level", [0.0, 1.0, -0.1, 1.5, float("nan"), None])
def test_bootstrap_rejects_a_level_outside_zero_and_one(level):
    with pytest.raises(ValueError):
        bootstrap_ci(daily(RS12), level=level)


def test_bootstrap_rejects_no_resamples():
    with pytest.raises(ValueError):
        bootstrap_ci(daily(RS12), n=0)


# --- attribution -----------------------------------------------------------------------------

def four() -> list[ShadowOutcome]:
    """Four shadow trades with a known R and one without (left out of every R table)."""
    return [so("t1", 2.0, blockers=["bias"], verdicts={"base": "bias", "loose": ""}, score=72.0),
            so("t2", -1.0, blockers=["bias", "regime"], verdicts={"base": "bias", "loose": "", "score70": "bias"},
               score=55.0, kind="pullback"),
            so("t3", -1.1, verdicts={"base": "", "loose": "", "score70": "score"}, score=64.9),
            so("t4", 0.03, blockers=["regime"], verdicts={"base": "regime", "loose": ""}, score=60.0, kind="reclaim"),
            so("t5", None, blockers=["bias"], verdicts={"base": "bias"}, score=90.0, kind="donchian")]


def test_attribution_keys_and_empty_input():
    a = attribution([])
    assert list(a) == ["blockers", "books", "score_buckets", "kinds", "features", "costs"]
    assert a["blockers"] == a["books"] == a["score_buckets"] == a["kinds"] == a["costs"] == {}
    assert a["features"] == {"news_count_1h": {}, "news_sentiment_1h": {}, "fed_cut_next": {}, "fed_cut_d24h": {}}


def test_attribution_blockers_split_removed_and_kept():
    b = attribution(four())["blockers"]
    assert list(b) == ["bias", "regime"]
    assert b["bias"] == {"removed": 2, "removed_losses": 1, "removed_mean_r": approx(0.5),
                         "kept": 2, "kept_mean_r": approx(-0.535)}
    assert b["regime"] == {"removed": 2, "removed_losses": 1, "removed_mean_r": approx(-0.485),
                           "kept": 2, "kept_mean_r": approx(0.45)}


def test_attribution_reads_each_code_once_and_accepts_a_blocker_map():
    rows = [so("a", -2.0, blockers=["bias", "bias"]), so("b", 1.0)]
    rows[1].blockers = {"bias": "against the higher-timeframe trend"}       # Setup-style code -> sentence
    b = attribution(rows)["blockers"]["bias"]
    assert (b["removed"], b["removed_losses"], b["kept"], b["kept_mean_r"]) == (2, 1, 0, None)
    assert b["removed_mean_r"] == approx(-0.5)


def test_attribution_books_from_each_verdict():
    bk = attribution(four())["books"]
    assert list(bk) == ["base", "loose", "score70"]                          # the registered book order
    assert bk["base"] == {"removed": 3, "removed_losses": 1, "removed_mean_r": approx(1.03 / 3), "kept": 1,
                          "kept_mean_r": approx(-1.1), "by_code": {"bias": 2, "regime": 1}}
    assert bk["loose"] == {"removed": 0, "removed_losses": 0, "removed_mean_r": None, "kept": 4,
                           "kept_mean_r": approx(-0.0175), "by_code": {}}
    # score70 has no verdict on t1 and t4 (as for a book added later): they count for neither side
    assert bk["score70"] == {"removed": 2, "removed_losses": 2, "removed_mean_r": approx(-1.05), "kept": 0,
                             "kept_mean_r": None, "by_code": {"bias": 1, "score": 1}}


def test_attribution_score_buckets_and_kinds():
    a = attribution(four())
    assert a["score_buckets"] == {"50-60": {"n": 1, "mean_r": approx(-1.0)},
                                  "60-70": {"n": 2, "mean_r": approx(-0.535)},
                                  "70-80": {"n": 1, "mean_r": approx(2.0)}}
    assert list(a["score_buckets"]) == ["50-60", "60-70", "70-80"]
    assert a["kinds"] == {"breakout": {"n": 2, "mean_r": approx(0.45)}, "pullback": {"n": 1, "mean_r": approx(-1.0)},
                          "reclaim": {"n": 1, "mean_r": approx(0.03)}}
    assert list(a["kinds"]) == ["breakout", "pullback", "reclaim"]


def test_attribution_feature_buckets_with_none_and_damaged_values():
    rows = [
        so("a", 1.0, features={"news_count_1h": 0, "news_sentiment_1h": -0.2, "fed_cut_next": 0.3,
                               "fed_cut_d24h": -0.05}),
        so("b", -1.0, features={"news_count_1h": 2, "news_sentiment_1h": 0.2001, "fed_cut_next": 0.7,
                                "fed_cut_d24h": 0.0501}),
        so("c", 0.5, features={"news_count_1h": 3, "news_sentiment_1h": -0.21, "fed_cut_next": 0.71,
                               "fed_cut_d24h": -0.06}),
        so("d", -0.5, features={"news_count_1h": None, "news_sentiment_1h": None, "fed_cut_next": None,
                                "fed_cut_d24h": None}),                                   # feeds unavailable
        so("e", 2.0, features={}),                                                        # no digest at all
        so("f", -2.0, features={"news": {"count_1h": 1, "sentiment_1h": 0.2},             # Snapshot-style digests
                                "polymarket": {"fed_cut_next": 0.29, "fed_cut_d24h": 0.05}}),
        so("g", 3.0, features={"news_count_1h": True, "news_sentiment_1h": float("nan"), "fed_cut_next": "0.5",
                               "fed_cut_d24h": 1.5}),                                     # damaged
        so("h", 0.0, features={"news_count_1h": 1.5, "news_sentiment_1h": 1.01, "fed_cut_next": -0.01,
                               "fed_cut_d24h": float("inf")}),                            # out of range
    ]
    f = attribution(rows)["features"]
    n = {name: {k: v["n"] for k, v in buckets.items()} for name, buckets in f.items()}
    assert n["news_count_1h"] == {"0": 1, "1-2": 2, "3+": 1, "unknown": 4}
    assert n["news_sentiment_1h"] == {"below -0.2": 1, "-0.2 to 0.2": 2, "above 0.2": 1, "unknown": 4}
    assert n["fed_cut_next"] == {"below 0.3": 1, "0.3-0.7": 2, "above 0.7": 1, "unknown": 4}
    assert n["fed_cut_d24h"] == {"below -0.05": 1, "-0.05 to 0.05": 2, "above 0.05": 1, "unknown": 4}
    assert [list(b) for b in f.values()] == [["0", "1-2", "3+", "unknown"],
                                             ["below -0.2", "-0.2 to 0.2", "above 0.2", "unknown"],
                                             ["below 0.3", "0.3-0.7", "above 0.7", "unknown"],
                                             ["below -0.05", "-0.05 to 0.05", "above 0.05", "unknown"]]
    assert f["news_count_1h"]["unknown"]["mean_r"] == approx((-0.5 + 2.0 + 3.0 + 0.0) / 4)
    assert f["fed_cut_next"]["0.3-0.7"] == {"n": 2, "mean_r": approx(0.0)}


def plan_row(tid: str, symbol: str, stop_pct, cost_r: float, net_r: float | None = -1.0) -> ShadowOutcome:
    """A shadow trade whose base plan passed (features["books"]["base"], 6.11) with this 15m stop distance."""
    return so(tid, net_r, symbol=symbol, features={"stop_pct": {"15m": stop_pct, "5m": 0.004},
                                                   "books": {"base": {"cost_r": cost_r, "leverage": 20, "cap": 15.0}}})


def test_attribution_costs_by_symbol_and_base_stop_band():
    # The bands are the leverage rungs of 6.8 (a planned loss of 100 x L x (stop + 0.15%) <= $15): a stop of
    # exactly 0.60% still fits 20x, exactly 1.35% still fits 10x and exactly 2.85% still fits 5x.
    rows = [plan_row("a", "BTC", 0.0055, 0.20),
            plan_row("b", "BTC", 0.006, 0.24),                  # exactly 0.6%: still the 20x band
            plan_row("c", "BTC", 0.00601, 0.10),
            plan_row("d", "ETH", 0.0135, 0.08),                 # exactly 1.35%: still the 10x band
            plan_row("e", "ETH", 0.01351, 0.07),
            plan_row("f", "ETH", 0.0285, 0.06),                 # exactly 2.85%: still the 5x band
            plan_row("g", "ETH", 0.02851, 0.05),                # wider: skipped by every book (loss_cap)
            plan_row("h", "SOL", None, 0.30),                   # stop distance unknown
            plan_row("i", "SOL", 0.01, 0.12, net_r=None),       # the cost needs no result
            so("j", 1.0, symbol="SOL", features={"stop_pct": {"15m": 0.01}, "books": {"loose": {"cost_r": 0.5}}})]
    c = attribution(rows)["costs"]
    assert list(c) == ["BTC", "ETH", "SOL"]
    assert c["BTC"] == {"below 0.6%": {"n": 2, "mean_cost_r": approx(0.22)},
                        "0.6-1.35%": {"n": 1, "mean_cost_r": approx(0.10)}}
    assert c["ETH"] == {"0.6-1.35%": {"n": 1, "mean_cost_r": approx(0.08)},
                        "1.35-2.85%": {"n": 2, "mean_cost_r": approx(0.065)},
                        "wider": {"n": 1, "mean_cost_r": approx(0.05)}}
    assert list(c["ETH"]) == ["0.6-1.35%", "1.35-2.85%", "wider"]
    assert c["SOL"] == {"0.6-1.35%": {"n": 1, "mean_cost_r": approx(0.12)},
                        "unknown": {"n": 1, "mean_cost_r": approx(0.30)}}
    assert list(c["SOL"]) == ["0.6-1.35%", "unknown"]


def test_attribution_costs_read_the_stop_distance_defensively():
    row = so("a", -1.0, entry=200.0, features={"stop_pct": {"15m": 0.02}, "books": {"base": {"cost_r": 0.2}}})
    duck = SimpleNamespace(**{f.name: getattr(row, f.name) for f in dataclasses.fields(ShadowOutcome)}, stop=198.9)
    assert list(attribution([duck])["costs"]["BTC"]) == ["below 0.6%"]      # the outcome's own stop, 0.55% away
    assert list(attribution([row])["costs"]["BTC"]) == ["1.35-2.85%"]       # else the setup digest's 15m stop
    flat = so("b", -1.0, features={"stop_pct": 0.007, "books": {"base": {"cost_r": 0.2}}})
    named = so("c", -1.0, features={"stop_pct_15m": 0.03, "books": {"base": {"cost_r": 0.2}}})
    assert list(attribution([flat, named])["costs"]["BTC"]) == ["0.6-1.35%", "wider"]


def test_attribution_survives_damaged_rows():
    rows = [so("a", 1.0), SimpleNamespace(net_r=-1.0), SimpleNamespace(net_r="x", blockers="bias"),
            so("b", float("nan")), so("c", -1.0)]
    rows[-1].verdicts, rows[-1].features, rows[-1].blockers = ["not", "a", "map"], "junk", "bias"
    a = attribution(rows)
    assert a["blockers"] == {"bias": {"removed": 1, "removed_losses": 1, "removed_mean_r": approx(-1.0),
                                      "kept": 2, "kept_mean_r": approx(0.0)}}
    assert {k: v["n"] for k, v in a["kinds"].items()} == {"breakout": 2, "unknown": 1}
    assert a["books"] == {} and a["costs"] == {}


def test_attribution_does_not_depend_on_row_order():
    rows = four() + [plan_row("p", "ETH", 0.01, 0.1)]
    assert attribution(rows[::-1]) == attribution(rows)


# --- compare ---------------------------------------------------------------------------------

def test_compare_mixed_shared_and_only_trigger_ids():
    base = [tp("T1", 10.0), tp("T2", -10.0, day=1), tp("T3", 5.0, day=2)]
    book = [tp("T2", -5.0, day=1), tp("T3", 15.0, day=2), tp("T4", 20.0, day=3)]
    c = compare(book, base)
    assert list(c) == ["shared", "base_only", "book_only"]
    assert c["shared"] == {"n": 2, "mean_diff_r": approx(0.75), "mean_diff_usd": approx(7.5), "ci": None, "level": 0.95}
    assert c["base_only"] == {"n": 1, "mean_r": approx(1.0), "ci": None}
    assert c["book_only"] == {"n": 1, "mean_r": approx(2.0), "ci": None}


def test_compare_disjoint_trigger_ids():
    c = compare([tp("T3", 5.0)], [tp("T1", 10.0), tp("T2", -10.0, day=1)])
    assert c["shared"] == {"n": 0, "mean_diff_r": None, "mean_diff_usd": None, "ci": None, "level": 0.95}
    assert c["base_only"] == {"n": 2, "mean_r": approx(0.0), "ci": None}
    assert c["book_only"] == {"n": 1, "mean_r": approx(0.5), "ci": None}


def test_compare_shared_trigger_ids_get_an_interval_from_ten_pairs():
    base = [tp(f"T{i}", 10.0 * r, day=i) for i, r in enumerate(RS12)]
    book = [tp(f"T{i}", 10.0 * (r + 0.1 * (i % 3)), day=i) for i, r in enumerate(RS12)]
    c = compare(book, base, level=0.9)
    shared = c["shared"]
    assert shared["n"] == 12 and shared["level"] == 0.9 and shared["mean_diff_r"] == approx(0.1)
    lo, hi = shared["ci"]
    assert lo <= shared["mean_diff_r"] <= hi
    assert c["base_only"] == c["book_only"] == {"n": 0, "mean_r": None, "ci": None}
    assert compare(book, base, level=0.9) == c
    wide = compare(book, base, level=0.99)["shared"]["ci"]
    assert wide[0] <= lo and hi <= wide[1]
    assert compare(book[:9], base[:9])["shared"]["ci"] is None
    alone = compare([], base)
    assert alone["shared"]["n"] == 0 and alone["base_only"]["n"] == 12
    assert alone["base_only"]["ci"] == bootstrap_ci(base)


def test_compare_combines_pieces_before_pairing():
    base = [tp("SOL:long:breakout:s1", 10.0)]
    c = compare(list(scaled("s1", opened_at=T0 + H)), base)
    assert c["shared"]["n"] == 1 and c["book_only"]["n"] == 0
    assert c["shared"]["mean_diff_r"] == approx(2.8245 - 1.0) and c["shared"]["mean_diff_usd"] == approx(18.245)


def test_compare_pairs_a_reused_trigger_id_by_the_nearest_entry():
    base = [tp("T6", 10.0, day=0), tp("T6", -10.0, day=2)]
    book = [piece("k", net=-5.0, trigger_id="T6", opened_at=T0 + 2 * DAY + H + 60)]   # the second setup, a minute later
    c = compare(book, base)
    assert c["shared"]["n"] == 1 and c["shared"]["mean_diff_r"] == approx(0.5)
    assert c["base_only"] == {"n": 1, "mean_r": approx(1.0), "ci": None}


def test_compare_pairs_the_same_id_only_within_four_hours():
    base = [tp("T7", 10.0)]
    near = [piece("k", net=-5.0, trigger_id="T7", opened_at=T0 + H + 4 * H)]
    far = [piece("k", net=-5.0, trigger_id="T7", opened_at=T0 + H + 4 * H + 1)]
    assert compare(near, base)["shared"]["n"] == 1
    c = compare(far, base)
    assert (c["shared"]["n"], c["base_only"]["n"], c["book_only"]["n"]) == (0, 1, 1)


def test_compare_leaves_positions_without_a_trigger_id_unpaired():
    c = compare([tp("", 5.0)], [tp("", 10.0)])
    assert (c["shared"]["n"], c["base_only"]["n"], c["book_only"]["n"]) == (0, 1, 1)


def test_compare_rejects_a_bad_level():
    with pytest.raises(ValueError):
        compare([], [], level=1.0)


# --- equity_curve ----------------------------------------------------------------------------

def test_equity_curve_follows_close_time_one_point_per_position():
    a = piece("a", net=10.0, opened_at=T0, closed_at=T0 + 3 * H)
    p1, p2 = scaled("b", opened_at=T0)                                     # closes at T0 + 5 h, net 28.245
    c = piece("c", net=-4.0, opened_at=T0 + H, closed_at=T0 + 2 * H)
    assert equity_curve([p2, a, c, p1], 1000.0) == [(T0 + 2 * H, approx(996.0)), (T0 + 3 * H, approx(1006.0)),
                                                    (T0 + 5 * H, approx(1034.245))]
    assert equity_curve([], 1000.0) == []
    with pytest.raises(ValueError):
        equity_curve([a], float("inf"))


# --- by_day ----------------------------------------------------------------------------------

def day_row(day: int, closed: int, wins: int, net: float, equity: float | None, change: float | None) -> dict:
    return {"day": date(2026, 12, day), "closed": closed, "wins": wins, "net": approx(net), "equity": equity,
            "change": None if change is None else approx(change)}


def test_by_day_runs_from_local_midnight_and_keeps_added_paper_money_out_of_the_change():
    mid = utc(2026, 12, 23, 8)                                             # midnight in Los Angeles
    trades = [piece("a", net=-30.0, closed_at=mid + H), piece("b", net=10.0, closed_at=mid + DAY - 1),
              piece("c", net=-140.0, closed_at=mid + DAY),                 # the first second of the next day
              piece("d", net=25.0, closed_at=mid + 3 * DAY + H)]
    equity = [(mid - 600, 990.0), (mid - 300, 1000.0), (mid + 600, 970.0), (mid + 23 * H, 985.0),
              (mid + DAY + 300, 1840.0), (mid + 2 * DAY + H, 1850.0)]
    assert by_day(trades, TZ, equity, added=[(mid + DAY, 1000.0)], start=(mid - 300, 1000.0)) == [
        day_row(23, 2, 1, -20.0, 985.0, -15.0),                            # from `start`, whatever came before it
        day_row(24, 1, 0, -140.0, 1840.0, -145.0),                         # 1840 - 985 - 1000 added
        day_row(25, 0, 0, 0.0, 1850.0, 10.0),                              # nothing closed, open trades moved
        day_row(26, 1, 1, 25.0, None, None)]                               # not sampled


def test_by_day_starts_from_the_first_sample_when_there_is_none_before():
    mid = utc(2026, 12, 23, 8)
    assert by_day([], TZ, [(mid + 5 * H, 1004.0), (mid + 300, 1000.0)]) == [day_row(23, 0, 0, 0.0, 1004.0, 4.0)]


def test_equity_at_is_the_last_sample_up_to_then_else_what_the_closed_results_say():
    trades = [piece("a", net=-30.0, closed_at=T0 + H), piece("b", net=-140.0, closed_at=T0 + 2 * H),
              piece("c", net=500.0, closed_at=T0 + 9 * H)]
    added = [(T0 + 2 * H, 1000.0), (T0 + 20 * H, 1000.0)]
    samples = [(T0 + 4 * H, 1811.0), (T0 + 3 * H, 1822.0), (T0 + 8 * H, 1833.0)]
    assert equity_at(T0 + 5 * H, samples, trades, 1000.0, added) == (T0 + 4 * H, 1811.0)
    assert equity_at(T0 + 3 * H, samples, trades, 1000.0, added) == (T0 + 3 * H, 1822.0)
    assert equity_at(T0 + 2 * H, samples, trades, 1000.0, added) == (T0 + 2 * H, approx(1830.0))
    assert equity_at(T0, None, [], 1000.0) == (T0, 1000.0)                 # a book that has done nothing yet
    with pytest.raises(ValueError):
        equity_at(T0, samples, trades, float("nan"))


def test_by_day_counts_a_position_once_and_survives_damaged_rows():
    mid = utc(2026, 12, 23, 8)
    p1, p2 = scaled("s", opened_at=mid)                                    # two pieces of one position
    rows = by_day([p1, p2, piece("x", net=5.0, closed_at=float("nan")), None], TZ, [(mid, None), None, "?"])
    assert [(r["day"], r["closed"]) for r in rows] == [(date(2026, 12, 23), 1)]
    assert by_day([], TZ) == []
    with pytest.raises(ValueError):
        by_day([], "Mars/Olympus")


# --- slippage_stress -------------------------------------------------------------------------

@pytest.mark.parametrize("reason", sorted(STOP_REASONS))
def test_slippage_stress_on_stop_exits(reason):
    # notional 1,000: entry 2 bps + stop 5 bps = $0.70 of modelled slippage
    assert slippage_stress([piece("a", net=10.0, reason=reason)], COSTS) == {1.5: approx(9.65), 2.0: approx(9.30)}


@pytest.mark.parametrize("reason", ["time", "event", "risk_off", "end_of_data", "manual"])
def test_slippage_stress_on_market_closes(reason):
    # entry 2 bps + a market close at entry-style slippage 2 bps = $0.40
    assert slippage_stress([piece("a", net=10.0, reason=reason)], COSTS) == {1.5: approx(9.80), 2.0: approx(9.60)}


@pytest.mark.parametrize("reason", ["liquidation", "take_profit"])
def test_slippage_stress_without_exit_slippage(reason):
    assert slippage_stress([piece("a", net=10.0, reason=reason)], COSTS) == {1.5: approx(9.90), 2.0: approx(9.80)}


def test_slippage_stress_treats_an_unknown_exit_like_a_market_close():
    assert slippage_stress([piece("a", net=10.0, reason="odd")], COSTS) == {1.5: approx(9.80), 2.0: approx(9.60)}


def test_slippage_stress_counts_the_entry_once_per_position_on_its_first_piece():
    # entry 2 bps on the whole 1,000 once; the partial (maker) 0; the trail stop 5 bps on the last 500
    slip = 1000 * 2 / 1e4 + 500 * 5 / 1e4
    assert slippage_stress(list(scaled())[::-1], COSTS) == {1.5: approx(28.245 - 0.5 * slip),
                                                             2.0: approx(28.245 - slip)}


def test_slippage_stress_mults_and_empty_input():
    assert slippage_stress([], COSTS) == {1.5: 0.0, 2.0: 0.0}
    btc = [piece("a", net=10.0, reason="stop_initial", qty=0.5, entry=60000.0)]      # notional 30,000: $21 modelled
    assert slippage_stress(btc, COSTS, mults=(1.0, 3.0)) == {1.0: approx(10.0), 3.0: approx(10.0 - 42.0)}
    wide = dict(COSTS, stop_slippage_bps=10.0)
    assert slippage_stress(btc, wide, mults=(2.0,)) == {2.0: approx(10.0 - 36.0)}


def test_slippage_stress_net_matches_the_summary_net():
    rows = [*scaled(), piece("open", 1, net=4.0, reason="partial", partial=True, opened_at=T0 + DAY),   # still open
            piece("t", net=-3.0, reason="time", opened_at=T0 + 2 * DAY)]
    assert slippage_stress(rows, COSTS, mults=(1.0,))[1.0] == approx(summarize(rows, 1000.0, TZ)["net"])


def test_a_maker_entry_has_no_entry_slippage():
    row = piece("a", net=10.0, reason="stop_initial", meta={"maker": True})
    assert slippage_stress([row], COSTS) == {1.5: approx(9.75), 2.0: approx(9.50)}


def test_entry_slippage_is_taken_on_the_planned_notional_from_meta():
    # the broker copies the plan's notional into every piece: entry 2 bps of 2,000 plus the stop's
    # 5 bps of the piece's own 1,000 = $0.90
    row = piece("a", net=10.0, reason="stop_initial", meta={"maker": False, "notional": 2000.0})
    assert slippage_stress([row], COSTS) == {1.5: approx(10.0 - 0.45), 2.0: approx(10.0 - 0.90)}
    maker = piece("a", net=10.0, reason="stop_initial", meta={"maker": True, "notional": 2000.0})
    assert slippage_stress([maker], COSTS) == {1.5: approx(9.75), 2.0: approx(9.50)}
    for bad in (None, 0, -5.0, float("nan"), "2000", True, 1e300):        # unusable: qty x entry instead
        damaged = piece("a", net=10.0, reason="stop_initial", meta={"notional": bad})
        assert slippage_stress([damaged], COSTS) == {1.5: approx(9.65), 2.0: approx(9.30)}
    # a position in pieces counts the notional once, like the quantity it replaces
    p1, p2 = scaled()
    rows = [dataclasses.replace(r, meta={**r.meta, "notional": 3000.0}) for r in (p1, p2)]
    slip = 3000 * 2 / 1e4 + 500 * 5 / 1e4
    assert slippage_stress(rows, COSTS) == {1.5: approx(28.245 - 0.5 * slip), 2.0: approx(28.245 - slip)}


def test_slippage_stress_rejects_bad_settings():
    with pytest.raises(ValueError):
        slippage_stress([], {"entry_slippage_bps": 2.0})
    with pytest.raises(ValueError):
        slippage_stress([], dict(COSTS, stop_slippage_bps=float("nan")))
    with pytest.raises(ValueError):
        slippage_stress([], COSTS, mults=(float("nan"),))


# --- EXIT_BOOKS and purity -------------------------------------------------------------------

def test_exit_books_are_registered_books():
    books = set(PERPS_DEFAULTS["variants"])
    filters = {"loose", "score70", "score80", "confirm", "night", "fixed10", "conviction"}
    own = {"swing", "swing1h"}                     # their own entries and exits: judged on their own results
    assert EXIT_BOOKS == {"stop5m", "retest", "no_be", "quick", "ride", "scale", "flat_events"}
    assert EXIT_BOOKS <= books and filters <= books and EXIT_BOOKS.isdisjoint(filters | own)
    assert EXIT_BOOKS | filters | own | {"base"} == books                 # every book is judged one way or the other


def test_stats_is_pure():
    tree = ast.parse(Path(stats.__file__).read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add(node.module)
    allowed = {"__future__", "collections", "collections.abc", "datetime", "math", "random", "statistics", "typing",
               "unicodedata", "zoneinfo", "ctmc.perps.config", "ctmc.perps.models"}
    assert modules <= allowed, modules - allowed                           # no I/O, network, numpy or pandas
    attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not attrs & {"now", "utcnow", "today", "time", "time_ns", "monotonic"}   # no clock
