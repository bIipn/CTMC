"""risk.py: liquidation prices, stop floors, open risk, the trade plan and the portfolio gate
(docs/PERPS_SPEC.md 6.8, revision 2.1).

Expected numbers are re-derived here from the spec's formulas, not read back from the code. Settings
come from config.perps_section_config(None) and config.variant_config, never hand-copied, so a change
of the defaults fails a band test instead of drifting silently. The paper broker is built after
risk.py, so RiskGate is driven through a small duck-typed fake that has only what the gate reads.
"""
from __future__ import annotations

import dataclasses
import inspect
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from ctmc.perps import config, risk
from ctmc.perps.models import (SCRATCH_R, SIDES, SKIP_CODES, SYMBOLS, ClosedTrade, PendingOrder, Plan,
                               Position, Reject, Setup)

PCFG = config.perps_section_config(None)
BASE = config.variant_config(PCFG, "base")
COSTS = PCFG["costs"]
MMR = PCFG["maintenance_margin"]
MAXLEV = PCFG["max_leverage"]
TZ = PCFG["timezone"]
PRICES = {"BTC": 98_450.0, "ETH": 3_412.5, "SOL": 187.25, "DOGE": 0.15, "kPEPE": 0.012,
          "WIF": 1.80, "FARTCOIN": 0.90, "TRUMP": 8.50, "HYPE": 65.6, "ZEC": 690.0, "XRP": 0.756,
          "NEAR": 2.12, "PUMP": 0.00255, "ENA": 0.12, "ONDO": 0.155, "WLD": 0.245}
ZERO_COSTS = dict(COSTS, taker_fee=0.0, maker_fee=0.0, entry_slippage_bps=0.0, stop_slippage_bps=0.0)


def utc(*args: int) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


T0 = utc(2026, 6, 15, 17, 0)          # a summer Monday, 10:00 PDT


def sgn(side: str) -> int:
    return 1 if side == "long" else -1


def make_setup(symbol: str = "BTC", side: str = "long", stop_pct: float = 0.009, *, score: float = 70.0,
               stop5m_pct: float | None = None, atr: float | None = None, price: float | None = None,
               kind: str = "breakout") -> Setup:
    """A Setup through the real constructor; stop_pct is the stop's distance from the price."""
    price = PRICES[symbol] if price is None else price
    stop = price * (1 - sgn(side) * stop_pct)
    stops = {"15m": stop}
    if stop5m_pct is not None:
        stops["5m"] = price * (1 - sgn(side) * stop5m_pct)
    return Setup(symbol=symbol, side=side, ts=T0, kind=kind, trigger_id=f"{symbol}:{side}:{kind}:{round(price)}",
                 score=score, entry=price, stop=stop, stops=stops, atr=atr)


def plan(setup: Setup, vcfg: dict = BASE, **kw):
    return risk.plan_trade(setup, vcfg["risk"], COSTS, MMR[setup.symbol], MAXLEV[setup.symbol], **kw)


def expected(side: str, ref: float, stop: float, lev: float, rcfg: dict, costs: dict, mmr: float, *,
             spread: float | None = None, in_event: bool = False, maker: bool = False) -> dict:
    """Spec 6.8 step 4, written out independently of risk.py."""
    s = sgn(side)
    slip = 0.0 if maker else costs["entry_slippage_bps"] / 1e4 + (spread / 2 if spread is not None else 0.0)
    fill = ref * (1 + s * slip)
    mult = costs["event_slip_mult"] if in_event else 1.0
    stop_fill = stop * (1 - s * costs["stop_slippage_bps"] / 1e4 * mult)
    notional = rcfg["margin_usd"] * lev
    qty = notional / fill
    fees = notional * (costs["maker_fee"] if maker else costs["taker_fee"]) + qty * stop_fill * costs["taker_fee"]
    planned = qty * s * (fill - stop_fill) + fees
    cost = fees + qty * abs(stop - stop_fill) + qty * abs(fill - ref)
    liq = lev_liq(side, fill, lev, mmr)
    return {"fill": fill, "stop_fill": stop_fill, "notional": notional, "qty": qty, "fees_est": fees,
            "planned_loss": planned, "cost_usd": cost, "cost_r": cost / planned, "liq_price": liq,
            "r_dist": abs(fill - stop)}


def lev_liq(side: str, entry: float, lev: float, mmr: float) -> float:
    """Spec 6.8's isolated liquidation price (leverage form), for fixtures that must not lean on risk.py."""
    return entry * (1 - 1 / lev) / (1 - mmr) if side == "long" else entry * (1 + 1 / lev) / (1 + mmr)


def band_edge(symbol: str, lev: float, cap: float) -> float:
    """The long stop distance (a fraction of the price) at which planned_loss == cap at this leverage:
    spec 6.8 step 4 solved for the stop. A tighter stop plans at this rung, a wider one does not."""
    rcfg = BASE["risk"]
    ref = PRICES[symbol]
    fill = ref * (1 + COSTS["entry_slippage_bps"] / 1e4)
    keep = 1 - COSTS["stop_slippage_bps"] / 1e4            # long: stop_fill = stop * keep
    fee = COSTS["taker_fee"]
    notional = rcfg["margin_usd"] * lev
    qty = notional / fill
    # planned = qty * (fill - stop * keep) + notional * fee + qty * stop * keep * fee
    #         = notional * (1 + fee) - qty * stop * keep * (1 - fee)
    stop = (notional * (1 + fee) - cap) / (qty * keep * (1 - fee))
    return 1 - stop / ref


def make_position(symbol: str = "ETH", side: str = "long", *, entry: float = 100.0, stop: float | None = None,
                  qty: float = 10.0, fees_paid: float = 0.5, funding_paid: float = 0.0) -> Position:
    stop = entry * (1 - sgn(side) * 0.01) if stop is None else stop
    return Position(id=f"base-{symbol}-1", variant="base", symbol=symbol, side=side, opened_at=T0 - 3600,
                    entry=entry, qty=qty, leverage=10.0, margin=entry * qty / 10.0, stop=stop, initial_stop=stop,
                    liq_price=lev_liq(side, entry, 10.0, MMR[symbol]),
                    r_usd=15.0, r_dist=abs(entry - stop), fees_paid=fees_paid, funding_paid=funding_paid)


def position_from_plan(p: Plan) -> Position:
    """What the broker opens from a plan (spec 6.10): fill, qty and stop from the plan, the entry fee unallocated."""
    fee = p.notional * (COSTS["maker_fee"] if p.maker else COSTS["taker_fee"])
    return Position(id=f"base-{p.symbol}-2", variant="base", symbol=p.symbol, side=p.side, opened_at=T0,
                    entry=p.fill, qty=p.qty, leverage=p.leverage, margin=p.margin, stop=p.stop, initial_stop=p.stop,
                    liq_price=p.liq_price, r_usd=p.planned_loss, r_dist=p.r_dist, fees_paid=fee)


def make_closed(symbol: str = "ETH", side: str = "short", closed_at: float = T0 - 600, *, r: float | None = -1.0,
                net: float | None = None, r_usd: float = 15.0) -> ClosedTrade:
    """One combined row per finished position (piece 0), as broker.recent_positions returns them."""
    net = r * r_usd if net is None else net
    return ClosedTrade(id=f"base-{symbol}-{int(closed_at)}", variant="base", symbol=symbol, side=side,
                       opened_at=closed_at - 1800, closed_at=closed_at, entry=100.0, exit=99.0, qty=1.0,
                       leverage=10.0, margin=100.0, gross=net + 1.0, fees=1.0, funding=0.0, net=net,
                       r_multiple=r, reason="stop_initial", piece=0, meta={"pieces": 1})


def make_plan(symbol: str = "BTC", side: str = "long", planned_loss: float = 15.0) -> Plan:
    fill = PRICES[symbol]
    stop = fill * (1 - sgn(side) * 0.009)
    return Plan(symbol=symbol, side=side, leverage=10.0, margin=100.0, notional=1000.0, qty=1000.0 / fill,
                fill=fill, stop=stop, stop_fill=stop, liq_price=lev_liq(side, fill, 10.0, MMR[symbol]),
                fees_est=1.0, planned_loss=planned_loss, r_dist=abs(fill - stop), cost_usd=2.0,
                cost_r=2.0 / planned_loss, cap=15.0)


def make_pending(symbol: str = "SOL", side: str = "long", planned_loss: float = 15.0,
                 kind: str = "entry") -> PendingOrder:
    if kind == "entry":
        return PendingOrder(kind="entry", symbol=symbol, variant="base", created_at=T0 - 5, expires_at=T0 + 55,
                            setup=make_setup(symbol, side), plan=make_plan(symbol, side, planned_loss))
    return PendingOrder(kind="close", symbol=symbol, variant="base", created_at=T0 - 5, reason="time")


def three_losses(last: float) -> list[ClosedTrade]:
    """Three losing positions in a row on other symbols than the BTC setups, the last at `last`."""
    return [make_closed("ETH", "short", last - 1200, r=-1.0), make_closed("SOL", "short", last - 600, r=-0.6),
            make_closed("ETH", "short", last, r=-1.1)]


class FakeBroker:
    """Duck-typed stand-in for PerpsPaperBroker (spec 6.10), with only what RiskGate reads."""

    def __init__(self, positions=(), closed=(), risk_override=None, day_net=None):
        self.positions = {p.symbol: p for p in positions}
        self.closed = list(closed)                      # combined rows, newest last
        self.risk_override = dict(risk_override or {})  # symbol -> open risk in USD
        self._day_net = day_net                         # None: sum the closed rows of the local day
        self.tz_seen: list[str] = []
        self.recent_n: list[int] = []

    def open_risk(self, symbol=None, side=None):
        return sum(self.risk_override[sym] if sym in self.risk_override else risk.open_risk(pos, COSTS)
                   for sym, pos in self.positions.items()
                   if (symbol is None or sym == symbol) and (side is None or pos.side == side))

    def day_net(self, now, tz):
        self.tz_seen.append(tz)
        if self._day_net is not None:
            return self._day_net
        zone = ZoneInfo(tz)
        today = datetime.fromtimestamp(now, zone).date()
        return sum(t.net for t in self.closed if datetime.fromtimestamp(t.closed_at, zone).date() == today)

    def recent_positions(self, n=20):
        self.recent_n.append(n)
        return list(self.closed[-n:]) if n > 0 else []


def gate(**changes) -> risk.RiskGate:
    return risk.RiskGate(dict(BASE["risk"], **changes), TZ)


# --------------------------------------------------------------------------------------------- #
# liquidation_price


def test_liquidation_leverage_form_long_and_short():
    assert risk.liquidation_price("long", 100.0, 10, 0.02) == pytest.approx(100.0 * 0.9 / 0.98, rel=1e-12)
    assert risk.liquidation_price("short", 100.0, 10, 0.02) == pytest.approx(100.0 * 1.1 / 1.02, rel=1e-12)
    assert risk.liquidation_price("long", 100.0, 1, 0.5) == 0.0          # 1x long: only at a price of zero
    assert risk.liquidation_price("short", 100.0, 1, 0.5) == pytest.approx(200.0 / 1.5, rel=1e-12)


def test_liquidation_current_margin_form():
    entry, qty, lev, mmr = 3000.0, 0.5, 10.0, 0.02
    margin = entry * qty / lev
    for side in SIDES:
        by_leverage = risk.liquidation_price(side, entry, lev, mmr)
        by_margin = risk.liquidation_price(side, entry, lev, mmr, margin=margin, qty=qty)
        assert by_margin == pytest.approx(by_leverage, rel=1e-12)       # the same position, two forms
    assert risk.liquidation_price("long", entry, lev, mmr, margin=120.0, qty=qty) == \
        pytest.approx((entry - 120.0 / qty) / (1 - mmr), rel=1e-12)
    assert risk.liquidation_price("short", entry, lev, mmr, margin=120.0, qty=qty) == \
        pytest.approx((entry + 120.0 / qty) / (1 + mmr), rel=1e-12)


def test_a_long_whose_margin_covers_the_notional_is_never_liquidated():
    """Funding received can push a long's margin past its notional: the margin formula then goes below
    zero, and a price below zero is no price, so the long reads as never liquidated (0.0)."""
    assert risk.liquidation_price("long", 100.0, 10.0, 0.02, margin=1200.0, qty=10.0) == 0.0
    assert risk.liquidation_price("short", 100.0, 10.0, 0.02, margin=1200.0, qty=10.0) == \
        pytest.approx((100.0 + 120.0) / 1.02, rel=1e-12)


def test_funding_paid_moves_liquidation_closer_and_funding_received_moves_it_away():
    entry, qty, lev, mmr = 100.0, 10.0, 10.0, 0.0125
    margin = entry * qty / lev
    liq = {side: risk.liquidation_price(side, entry, lev, mmr, margin=margin, qty=qty) for side in SIDES}
    paid = {side: risk.liquidation_price(side, entry, lev, mmr, margin=margin - 5.0, qty=qty) for side in SIDES}
    got = {side: risk.liquidation_price(side, entry, lev, mmr, margin=margin + 5.0, qty=qty) for side in SIDES}
    assert got["long"] < liq["long"] < paid["long"] < entry
    assert entry < paid["short"] < liq["short"] < got["short"]


def test_liquidation_needs_leverage_of_one_or_more_and_mmr_below_one_over_leverage():
    with pytest.raises(ValueError):
        risk.liquidation_price("long", 100.0, 0.5, 0.01)
    for bad in (0.0, -0.01, 0.1, 0.2):                                 # 0.1 == 1/10 is already too much
        with pytest.raises(ValueError):
            risk.liquidation_price("long", 100.0, 10, bad)
    assert risk.liquidation_price("long", 100.0, 10, 0.0999) > 0
    for bad_entry in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            risk.liquidation_price("long", bad_entry, 10, 0.01)
    with pytest.raises(ValueError):
        risk.liquidation_price("long", 100.0, float("nan"), 0.01)


def test_liquidation_margin_and_qty_come_together():
    with pytest.raises(ValueError):
        risk.liquidation_price("long", 100.0, 10, 0.01, margin=100.0)
    with pytest.raises(ValueError):
        risk.liquidation_price("long", 100.0, 10, 0.01, qty=10.0)
    with pytest.raises(ValueError):
        risk.liquidation_price("long", 100.0, 10, 0.01, margin=100.0, qty=0.0)


def test_liquidation_unknown_side_raises():
    with pytest.raises(ValueError):
        risk.liquidation_price("flat", 100.0, 10, 0.01)


# --------------------------------------------------------------------------------------------- #
# cost helpers: one definition, in config.py


def test_cost_helpers_are_reexported_not_copied():
    assert risk.cost_frac is config.cost_frac
    assert risk.cost_floor is config.cost_floor
    assert {"cost_frac", "cost_floor"} <= set(risk.__all__)
    source = inspect.getsource(risk)
    assert "def cost_frac" not in source and "def cost_floor" not in source


# --------------------------------------------------------------------------------------------- #
# stop_floor


def test_stop_floor_15m_is_the_largest_of_noise_atr_and_costs():
    strat = {"stop_min_atr": 1.0}                              # all stop_floor reads from strategy ...
    rsk = {"min_stop_pct": 0.0025, "max_cost_share": 0.25}     # ... and from risk (config.py's sections)
    entry = 100.0
    cost_part = config.cost_floor(COSTS, 0.25) * entry
    assert risk.stop_floor(entry, 0.1, "15m", strat, rsk, COSTS) == pytest.approx(cost_part, rel=1e-12)
    assert risk.stop_floor(entry, 2.0, "15m", strat, rsk, COSTS) == pytest.approx(2.0, rel=1e-12)
    assert risk.stop_floor(entry, 2.0, "15m", {"stop_min_atr": 1.5}, rsk, COSTS) == pytest.approx(3.0, rel=1e-12)
    assert risk.stop_floor(entry, 0.1, "15m", strat, dict(rsk, min_stop_pct=0.01), COSTS) == \
        pytest.approx(1.0, rel=1e-12)
    # the real base sections give the same as the formula
    atr = 0.3
    want = max(BASE["risk"]["min_stop_pct"] * entry, BASE["strategy"]["stop_min_atr"] * atr,
               config.cost_floor(COSTS, BASE["risk"]["max_cost_share"]) * entry)
    assert risk.stop_floor(entry, atr, "15m", BASE["strategy"], BASE["risk"], COSTS) == pytest.approx(want, rel=1e-12)


def test_stop_floor_15m_unknown_atr_is_none():
    assert risk.stop_floor(100.0, None, "15m", BASE["strategy"], BASE["risk"], COSTS) is None
    for bad in (float("nan"), float("inf"), -1.0):
        assert risk.stop_floor(100.0, bad, "15m", BASE["strategy"], BASE["risk"], COSTS) is None


def test_stop_floor_5m_needs_no_atr():
    s5 = config.variant_config(PCFG, "stop5m")
    entry = PRICES["ETH"]
    want = max(s5["risk"]["min_stop_pct"], config.cost_floor(COSTS, s5["risk"]["max_cost_share"])) * entry
    assert risk.stop_floor(entry, None, "5m", s5["strategy"], s5["risk"], COSTS) == pytest.approx(want, rel=1e-12)
    assert risk.stop_floor(entry, 50.0, "5m", s5["strategy"], s5["risk"], COSTS) == pytest.approx(want, rel=1e-12)
    want_base = max(BASE["risk"]["min_stop_pct"], config.cost_floor(COSTS, BASE["risk"]["max_cost_share"])) * entry
    assert risk.stop_floor(entry, None, "5m", BASE["strategy"], BASE["risk"], COSTS) == \
        pytest.approx(want_base, rel=1e-12)
    assert want_base > want            # a 25% cost share needs a wider stop than the stop5m book's 45%


def test_stop_floor_counts_a_known_spread_and_ignores_a_bad_one():
    entry, atr = 100.0, 0.01
    plain = risk.stop_floor(entry, atr, "15m", BASE["strategy"], BASE["risk"], COSTS)
    wide = risk.stop_floor(entry, atr, "15m", BASE["strategy"], BASE["risk"], COSTS, spread_frac=0.0004)
    assert wide == pytest.approx(config.cost_floor(COSTS, BASE["risk"]["max_cost_share"], 0.0004) * entry, rel=1e-12)
    assert wide > plain
    for bad in (float("nan"), float("inf"), -0.0004):           # untrusted network numbers: unknown, no discount
        assert risk.stop_floor(entry, atr, "15m", BASE["strategy"], BASE["risk"], COSTS, spread_frac=bad) == plain


@pytest.mark.parametrize("basis", ["4h", "1h"])
def test_stop_floor_of_a_long_hold_basis_needs_no_15m_atr_and_covers_the_costs(basis):
    """The long-hold bases: the stop is a multiple of that timeframe's ATR, so only the noise and cost
    floors apply."""
    entry = PRICES["ETH"]
    want = max(BASE["risk"]["min_stop_pct"], config.cost_floor(COSTS, BASE["risk"]["max_cost_share"])) * entry
    assert risk.stop_floor(entry, None, basis, BASE["strategy"], BASE["risk"], COSTS) == pytest.approx(want, rel=1e-12)
    assert risk.stop_floor(entry, 50.0, basis, BASE["strategy"], BASE["risk"], COSTS) == pytest.approx(want, rel=1e-12)
    wide = risk.stop_floor(entry, None, basis, BASE["strategy"], BASE["risk"], COSTS, spread_frac=0.0004)
    assert wide == pytest.approx(config.cost_floor(COSTS, BASE["risk"]["max_cost_share"], 0.0004) * entry, rel=1e-12)
    assert risk.stop_floor(None, None, basis, BASE["strategy"], BASE["risk"], COSTS) is None


@pytest.mark.parametrize("basis", ["4h", "1h"])
def test_widen_stop_leaves_a_wide_long_hold_stop_alone_and_floors_a_tight_one(basis):
    assert widen("long", 100.0, 92.5, None, basis=basis) == 92.5           # 3 x ATR away: far past the floor
    assert widen("short", 100.0, 107.5, None, basis=basis) == 107.5
    floor = risk.stop_floor(100.0, None, basis, BASE["strategy"], BASE["risk"], COSTS)
    assert widen("long", 100.0, 99.9, None, basis=basis) == pytest.approx(100.0 - floor)


def test_plan_trade_takes_the_4h_stop_of_a_swing_setup():
    price = PRICES["ETH"]
    setup = Setup(symbol="ETH", side="long", ts=T0, kind="swing", trigger_id="ETH:long:swing:1", score=40.0,
                  entry=price, stop=price * 0.92, stops={"4h": price * 0.92})
    rcfg = dict(BASE["risk"], leverage_ladder=[10, 5, 3, 2, 1], max_loss_usd=20.0, min_notional_usd=100.0)
    p = risk.plan_trade(setup, rcfg, COSTS, MMR["ETH"], MAXLEV["ETH"], basis="4h")
    assert isinstance(p, Plan) and (p.basis, p.stop) == ("4h", price * 0.92)
    assert p.leverage == 2 and p.planned_loss <= 20.0                     # $200 x 8.1% = $16.2; 3x would lose $24
    assert plan(setup).code == "stop"                                     # a swing setup has no 15m stop
    assert risk.plan_trade(setup, rcfg, COSTS, MMR["ETH"], MAXLEV["ETH"], basis="1h").code == "stop"   # nor a 1h one


def test_plan_trade_takes_the_1h_stop_of_a_swing1h_setup():
    price = PRICES["ETH"]
    setup = Setup(symbol="ETH", side="long", ts=T0, kind="swing1h", trigger_id="ETH:long:swing1h:1", score=40.0,
                  entry=price, stop=price * 0.96, stops={"1h": price * 0.96})
    rcfg = dict(BASE["risk"], leverage_ladder=[10, 5, 3, 2, 1], max_loss_usd=20.0, min_notional_usd=100.0)
    p = risk.plan_trade(setup, rcfg, COSTS, MMR["ETH"], MAXLEV["ETH"], basis="1h")
    assert isinstance(p, Plan) and (p.basis, p.stop) == ("1h", price * 0.96)
    assert p.leverage == 3 and p.planned_loss <= 20.0                     # $300 x 4.1% = $12.3; 5x would lose $20.5
    assert plan(setup).code == "stop"                                     # no 15m stop ...
    assert risk.plan_trade(setup, rcfg, COSTS, MMR["ETH"], MAXLEV["ETH"], basis="4h").code == "stop"   # ... nor a 4h one


@pytest.mark.parametrize("basis", ["2h", "", None, "15M", "5"])
def test_stop_floor_unknown_basis_raises(basis):
    with pytest.raises(ValueError):
        risk.stop_floor(100.0, 1.0, basis, BASE["strategy"], BASE["risk"], COSTS)


def test_stop_floor_unknown_entry_is_none():
    for bad in (None, float("nan"), 0.0, -5.0):
        assert risk.stop_floor(bad, 1.0, "15m", BASE["strategy"], BASE["risk"], COSTS) is None
        assert risk.stop_floor(bad, None, "5m", BASE["strategy"], BASE["risk"], COSTS) is None


# --------------------------------------------------------------------------------------------- #
# widen_stop


def widen(side, ref, stop, atr, basis="15m", vcfg=BASE, spread=None):
    return risk.widen_stop(side, ref, stop, atr, basis, vcfg["strategy"], vcfg["risk"], COSTS, spread)


def test_widen_stop_moves_a_tight_stop_out_to_the_floor():
    for symbol in SYMBOLS:
        ref = PRICES[symbol]
        atr = ref * 0.001                                       # a quiet market: the cost floor decides
        floor = risk.stop_floor(ref, atr, "15m", BASE["strategy"], BASE["risk"], COSTS)
        for side in SIDES:
            s = sgn(side)
            tight = ref * (1 - s * 0.003)
            out = widen(side, ref, tight, atr)
            assert s * (ref - out) >= floor                     # never short of the floor, not even by rounding
            assert out == pytest.approx(ref - s * floor, rel=1e-12)
            assert s * (ref - out) > s * (ref - tight)          # moved out, away from the price


def test_widen_stop_never_moves_a_stop_in():
    for side in SIDES:
        s = sgn(side)
        ref, atr = PRICES["ETH"], PRICES["ETH"] * 0.001
        wide = ref * (1 - s * 0.02)
        assert widen(side, ref, wide, atr) == wide
        once = widen(side, ref, ref * (1 - s * 0.001), atr)
        assert widen(side, ref, once, atr) == once              # a stop at the floor stays where it is


def test_widened_distance_is_never_short_of_the_floor():
    for i in range(300):
        ref = 0.37 + i * 517.123
        atr = ref * (0.0002 + (i % 9) * 0.0004)
        floor = risk.stop_floor(ref, atr, "15m", BASE["strategy"], BASE["risk"], COSTS)
        for side in SIDES:
            s = sgn(side)
            out = widen(side, ref, ref * (1 - s * 1e-4), atr)
            assert s * (ref - out) >= floor


def test_widen_stop_unknowns():
    assert widen("long", 100.0, None, 1.0) is None
    assert widen("long", 100.0, 99.9, None) is None                       # the 15m floor needs ATR(15m)
    assert widen("long", 100.0, float("nan"), 1.0) is None
    assert widen("long", None, 99.9, 1.0) is None                         # unknown price: unknown floor
    out = widen("long", 100.0, 99.9, None, basis="5m")                    # the 5m floor does not need ATR
    assert out == pytest.approx(100.0 - risk.stop_floor(100.0, None, "5m", BASE["strategy"], BASE["risk"], COSTS))


def test_widen_stop_leaves_a_wrong_side_stop_for_plan_trade_to_refuse():
    assert widen("long", 100.0, 100.5, 0.1) == 100.5
    assert widen("long", 100.0, 100.0, 0.1) == 100.0
    assert widen("short", 100.0, 99.5, 0.1) == 99.5
    setup = make_setup("BTC", stop_pct=-0.002)                            # a long stop above the price
    kept = widen("long", setup.entry, setup.stops["15m"], 50.0)
    assert kept == setup.stops["15m"]
    assert plan(setup, stop=kept).code == "stop"


def test_widen_stop_counts_the_spread():
    ref, atr = PRICES["BTC"], PRICES["BTC"] * 0.001
    tight = ref * 0.997
    assert widen("long", ref, tight, atr, spread=0.0005) < widen("long", ref, tight, atr)
    assert widen("short", ref, ref * 1.003, atr, spread=0.0005) > widen("short", ref, ref * 1.003, atr)


def test_widen_stop_unknown_basis_or_side_raises():
    with pytest.raises(ValueError):
        widen("long", 100.0, 99.0, 1.0, basis="2h")
    with pytest.raises(ValueError):
        widen("both", 100.0, 99.0, 1.0)


def test_cost_floor_widens_a_tight_15m_stop_instead_of_rejecting_it():
    """Revision 2.1: a stop too tight for the fees is widened to the floor, and plan_trade then passes the
    cost check at the default costs (the floor sits inside the 20x band)."""
    for symbol in ("BTC", "ETH", "SOL"):
        price = PRICES[symbol]
        setup = make_setup(symbol, stop_pct=0.003, atr=price * 0.001)
        assert plan(setup).code == "cost"                                 # as found: too tight for the costs
        wider = widen("long", price, setup.stops["15m"], setup.atr)
        p = plan(setup, stop=wider)
        assert isinstance(p, Plan), p
        assert p.cost_r <= BASE["risk"]["max_cost_share"]
        assert p.leverage == BASE["risk"]["leverage_ladder"][0] == 20
        # with a known spread: widened for it and planned with it, still within the cost share
        wider = widen("long", price, setup.stops["15m"], setup.atr, spread=0.0004)
        q = plan(setup, stop=wider, spread_frac=0.0004)
        assert isinstance(q, Plan), q
        assert q.cost_r <= BASE["risk"]["max_cost_share"]


# --------------------------------------------------------------------------------------------- #
# open_risk


def test_open_risk_formula_long_and_short():
    ss, fee = COSTS["stop_slippage_bps"] / 1e4, COSTS["taker_fee"]
    pos = make_position("ETH", "long", entry=100.0, stop=99.0, qty=10.0, fees_paid=0.5, funding_paid=0.2)
    stop_fill = 99.0 * (1 - ss)
    assert risk.open_risk(pos, COSTS) == pytest.approx(10 * (100 - stop_fill) + 10 * stop_fill * fee + 0.5 + 0.2,
                                                       rel=1e-12)
    pos = make_position("ETH", "short", entry=100.0, stop=101.0, qty=10.0, fees_paid=0.5, funding_paid=-0.3)
    stop_fill = 101.0 * (1 + ss)
    assert risk.open_risk(pos, COSTS) == pytest.approx(10 * (stop_fill - 100) + 10 * stop_fill * fee + 0.5 - 0.3,
                                                       rel=1e-12)


def test_open_risk_of_a_fresh_position_is_its_planned_loss():
    for symbol in SYMBOLS:
        for side in SIDES:
            p = plan(make_setup(symbol, side, stop_pct=0.009))
            assert risk.open_risk(position_from_plan(p), COSTS) == pytest.approx(p.planned_loss, rel=1e-12)


def test_open_risk_of_a_riding_position_is_zero():
    pos = make_position("ETH", "long", entry=100.0, stop=100.5, fees_paid=0.5)
    assert risk.open_risk(pos, COSTS) == 0.0
    pos = make_position("ETH", "short", entry=100.0, stop=99.5, fees_paid=0.5)
    assert risk.open_risk(pos, COSTS) == 0.0
    # at the breakeven stop of spec 6.9 a stop-out nets zero after both fees and the stop slippage
    taker, ss = COSTS["taker_fee"], COSTS["stop_slippage_bps"] / 1e4
    be = 100.0 * (1 + taker) / ((1 - taker) * (1 - ss))
    pos = make_position("ETH", "long", entry=100.0, stop=be, qty=10.0, fees_paid=10 * 100.0 * taker)
    assert risk.open_risk(pos, COSTS) == pytest.approx(0.0, abs=1e-9)


def test_open_risk_counts_unallocated_fees_and_funding():
    plain = risk.open_risk(make_position(fees_paid=0.0), COSTS)
    assert risk.open_risk(make_position(fees_paid=0.4), COSTS) == pytest.approx(plain + 0.4, rel=1e-12)
    assert risk.open_risk(make_position(fees_paid=0.0, funding_paid=1.5), COSTS) == pytest.approx(plain + 1.5, rel=1e-12)
    assert risk.open_risk(make_position(fees_paid=0.0, funding_paid=-1.5), COSTS) == pytest.approx(plain - 1.5, rel=1e-12)


def test_open_risk_of_a_broken_position_is_unlimited_never_zero():
    """A position restored with a price at or below zero, a negative qty or a number that is not finite
    must count as unlimited risk: the formula alone would read a short with a zero stop as risk 0."""
    for side in SIDES:
        assert math.isfinite(risk.open_risk(make_position("ETH", side), COSTS))
        for change in ({"stop": 0.0}, {"stop": -1.0}, {"entry": 0.0}, {"entry": -100.0}, {"qty": -10.0},
                       {"entry": float("nan")}, {"stop": float("inf")}, {"qty": None},
                       {"fees_paid": float("nan")}, {"funding_paid": None}):
            broken = dataclasses.replace(make_position("ETH", side), **change)
            assert risk.open_risk(broken, COSTS) == math.inf, (side, change)
    # what the gate then does with it: refuse, never wave it through as a riding position
    broken = dataclasses.replace(make_position("ETH", "short", entry=100.0, stop=101.0), stop=0.0)
    b = FakeBroker(positions=[broken], day_net=0.0)
    assert gate().allow(b, make_setup("BTC", "short"), make_plan("BTC", "short", 1.0), T0, {}).code == "cluster"
    assert gate().allow(b, make_setup("BTC", "long"), make_plan("BTC", "long", 1.0), T0, {}).code == "daily_loss"
    assert gate().status(b, T0) == "new entries paused: today's result or the open risk is unknown"


def test_an_int_too_big_for_a_float_is_unusable_not_a_crash():
    """json.loads turns a long run of digits into a Python int no float can hold, and math.isfinite then
    raises OverflowError. A number like that is unusable, as NaN is: never a crash in sizing or the gate."""
    huge = 10 ** 400
    strat, rcfg = BASE["strategy"], BASE["risk"]
    setup = make_setup("BTC", stop_pct=0.009)
    conv = config.variant_config(PCFG, "conviction")
    for big in (huge, -huge):
        assert risk.stop_floor(big, 1.0, "15m", strat, rcfg, COSTS) is None
        assert risk.stop_floor(100.0, big, "15m", strat, rcfg, COSTS) is None
        assert risk.stop_floor(100.0, 1.0, "15m", strat, rcfg, COSTS, big) == \
            risk.stop_floor(100.0, 1.0, "15m", strat, rcfg, COSTS)              # an unknown spread
        assert risk.widen_stop("long", 100.0, big, 1.0, "15m", strat, rcfg, COSTS) is None
        assert risk.widen_stop("long", big, 99.0, 1.0, "15m", strat, rcfg, COSTS) is None
        with pytest.raises(ValueError):
            risk.liquidation_price("long", big, 10, 0.01)
        assert plan(setup, spread_frac=big) == plan(setup)
        assert plan(setup, price=big).code == "price_unknown"
        assert plan(setup, stop=big).code == "stop"
        assert plan(make_setup(score=big), conv).code == "band"
        for name in ("entry", "qty", "stop", "fees_paid", "funding_paid"):
            assert risk.open_risk(dataclasses.replace(make_position(), **{name: big}), COSTS) == math.inf, name
    with pytest.raises(ValueError):
        gate().allow(FakeBroker(), setup, make_plan("BTC"), huge, {})
    with pytest.raises(ValueError):
        gate().status(FakeBroker(), huge)
    # a past position or a queued plan holding such a number is skipped or counted at the worst case
    late = dataclasses.replace(make_closed("SOL", "short", T0 - 300, r=-1.0), closed_at=huge)
    b = FakeBroker(closed=three_losses(T0 - 2400)[1:] + [late], day_net=0.0)
    assert gate().allow(b, setup, make_plan("BTC", planned_loss=10.0), T0, {}) is None
    assert gate().status(b, T0) == ""
    odd_r = dataclasses.replace(make_closed("BTC", "long", T0 - 60, r=-1.0), r_multiple=huge)
    b = FakeBroker(closed=[odd_r], day_net=0.0)
    assert gate().allow(b, setup, make_plan("BTC", planned_loss=10.0), T0, {}).code == "cooldown"  # the net decides
    po = dataclasses.replace(make_pending("ETH", "long"), plan=dataclasses.replace(make_plan("ETH"), planned_loss=huge))
    b = FakeBroker(day_net=0.0)
    assert gate().allow(b, setup, make_plan("BTC", planned_loss=15.0), T0, {"ETH": po}) is None
    assert gate().allow(b, setup, make_plan("BTC", planned_loss=15.01), T0, {"ETH": po}).code == "cluster"


# --------------------------------------------------------------------------------------------- #
# plan_trade


def test_plan_fills_every_field_from_the_spec_formulas():
    setup = make_setup("BTC", stop_pct=0.009)
    p = plan(setup)
    rcfg = BASE["risk"]
    e = expected("long", setup.entry, setup.stops["15m"], 10, rcfg, COSTS, MMR["BTC"])
    want = {"symbol": "BTC", "side": "long", "leverage": 10.0, "margin": rcfg["margin_usd"],
            "notional": e["notional"], "qty": e["qty"], "fill": e["fill"], "stop": setup.stops["15m"],
            "stop_fill": e["stop_fill"], "liq_price": e["liq_price"], "fees_est": e["fees_est"],
            "planned_loss": e["planned_loss"], "r_dist": e["r_dist"], "cost_usd": e["cost_usd"],
            "cost_r": e["cost_r"], "cap": rcfg["max_loss_usd"], "basis": "15m", "maker": False}
    assert set(want) == {f.name for f in dataclasses.fields(Plan)}       # every field models.Plan defines
    for name, value in want.items():
        got = getattr(p, name)
        if isinstance(value, float):
            assert got == pytest.approx(value, rel=1e-12), name
        else:
            assert got == value, name
    assert p.notional == pytest.approx(p.margin * p.leverage, rel=1e-12)


@pytest.mark.parametrize("symbol", ["BTC", "ETH", "SOL"])
def test_leverage_bands_at_default_costs(symbol):
    """Spec 4 and 6.8: with a $15 cap and $100 margin the rung follows the stop. The edges are solved
    from planned_loss == cap rather than taken from the spec's rounded 0.60 / 1.35 / 2.85."""
    rcfg = BASE["risk"]
    assert rcfg["size_mode"] == "fit_leverage" and rcfg["risk_by_score"] == []
    cap = rcfg["max_loss_usd"]
    top, mid, low = rcfg["leverage_ladder"]
    assert (top, mid, low) == (20, 10, 5)
    e_top, e_mid, e_low = (band_edge(symbol, lev, cap) for lev in (top, mid, low))
    assert 0.0056 < e_top < 0.009 < e_mid < 0.02 < e_low < 0.03
    for pct, lev in ((0.0056, top), (0.009, mid), (0.02, low)):
        p = plan(make_setup(symbol, stop_pct=pct))
        assert isinstance(p, Plan), (pct, p)
        assert p.leverage == lev and p.cap == cap and p.planned_loss <= cap
    assert plan(make_setup(symbol, stop_pct=0.03)) == Reject("loss_cap", "stop too wide for a $15 loss even at 5x")
    for edge, here, next_rung in ((e_top, top, mid), (e_mid, mid, low), (e_low, low, None)):
        inside = plan(make_setup(symbol, stop_pct=edge - 2e-6))
        outside = plan(make_setup(symbol, stop_pct=edge + 2e-6))
        assert inside.leverage == here
        if next_rung is None:
            assert outside.code == "loss_cap"
        else:
            assert outside.leverage == next_rung
    # the 5x rung is exactly the $500 minimum notional, which still passes
    assert plan(make_setup(symbol, stop_pct=0.02)).notional == rcfg["min_notional_usd"]


def test_planned_loss_exactly_at_the_cap_passes():
    setup = Setup(symbol="BTC", side="long", ts=T0, kind="breakout", trigger_id="BTC:long:breakout:100",
                  score=70.0, entry=100.0, stops={"15m": 99.25})
    p = risk.plan_trade(setup, BASE["risk"], ZERO_COSTS, MMR["BTC"], MAXLEV["BTC"])
    assert p.planned_loss == 15.0 == p.cap and p.leverage == 20              # 20 x 0.75: exactly $15
    q = risk.plan_trade(setup, BASE["risk"], ZERO_COSTS, MMR["BTC"], MAXLEV["BTC"], stop=99.24)
    assert q.leverage == 10                                                  # $15.20 at 20x: next rung


def test_no_stop_for_the_basis():
    setup = make_setup()                                                      # a 15m stop only
    r = plan(setup, basis="5m")
    assert r.code == "stop" and r.reason.startswith("no stop for this basis")
    setup.stops["15m"] = None
    assert plan(setup).code == "stop"
    for bad in (float("nan"), float("inf"), 0.0, -1.0):
        assert plan(make_setup(), stop=bad).code == "stop"


def test_unknown_price_is_refused():
    setup = make_setup()
    setup.entry = None
    assert plan(setup).code == "price_unknown"
    assert isinstance(plan(setup, price=PRICES["BTC"]), Plan)                # an explicit price is enough
    for bad in (float("nan"), 0.0, -3.0):
        assert plan(make_setup(), price=bad).code == "price_unknown"


def test_stop_must_be_on_the_losing_side_and_not_too_tight():
    def at(stop: float, side: str = "long"):
        setup = Setup(symbol="BTC", side=side, ts=T0, kind="breakout", trigger_id="BTC:x", score=70.0,
                      entry=100.0, stops={"15m": stop})
        return risk.plan_trade(setup, BASE["risk"], ZERO_COSTS, MMR["BTC"], MAXLEV["BTC"])

    r = at(101.0)
    assert r.code == "stop" and "below" in r.reason
    assert at(100.0).code == "stop"                                          # at the entry is not a stop
    r = at(99.0, "short")
    assert r.code == "stop" and "above" in r.reason
    # no costs, so nothing else decides: exactly min_stop_pct passes, a hair tighter does not
    assert BASE["risk"]["min_stop_pct"] == 0.0025
    assert isinstance(at(99.75), Plan)
    r = at(99.76)
    assert r.code == "stop" and "0.25% minimum" in r.reason
    assert isinstance(at(100.25, "short"), Plan)
    assert at(100.24, "short").code == "stop"


def test_cost_reject_says_how_big_the_costs_are():
    setup = make_setup("BTC", stop_pct=0.003)
    e = expected("long", setup.entry, setup.stops["15m"], 20, BASE["risk"], COSTS, MMR["BTC"])
    assert e["cost_r"] > BASE["risk"]["max_cost_share"]
    assert plan(setup) == Reject("cost", f"fees and slippage are {e['cost_r'] * 100:.0f}% of the risk: "
                                         f"stop too tight for the costs")


def test_cost_share_boundary_is_inclusive():
    setup = make_setup("BTC", stop_pct=0.004)
    loose = risk.plan_trade(setup, dict(BASE["risk"], max_cost_share=1.0), COSTS, MMR["BTC"], MAXLEV["BTC"])
    exact = risk.plan_trade(setup, dict(BASE["risk"], max_cost_share=loose.cost_r), COSTS, MMR["BTC"], MAXLEV["BTC"])
    assert isinstance(exact, Plan)
    below = risk.plan_trade(setup, dict(BASE["risk"], max_cost_share=math.nextafter(loose.cost_r, 0.0)), COSTS,
                            MMR["BTC"], MAXLEV["BTC"])
    assert below.code == "cost"


def test_cost_guard_fires_on_a_spread_the_floor_did_not_see():
    price = PRICES["ETH"]
    setup = make_setup("ETH", stop_pct=0.003, atr=price * 0.001)
    wider = widen("long", price, setup.stops["15m"], setup.atr)              # widened without a spread
    assert isinstance(plan(setup, stop=wider), Plan)
    assert plan(setup, stop=wider, spread_frac=0.002).code == "cost"


def test_fixed_leverage_over_the_symbol_maximum_is_refused_not_clamped():
    fixed = config.variant_config(PCFG, "fixed10")
    assert fixed["risk"]["size_mode"] == "fixed" and fixed["risk"]["leverage"] == 10
    r = risk.plan_trade(make_setup("BTC"), fixed["risk"], COSTS, MMR["BTC"], 5)
    assert r == Reject("leverage", "10x is over the 5x limit")
    margin = dict(fixed["risk"], size_mode="fit_margin")
    assert risk.plan_trade(make_setup("BTC"), margin, COSTS, MMR["BTC"], 5).code == "leverage"


def test_fixed_leverage_at_the_symbol_maximum_plans():
    """Only a leverage over the symbol's maximum is refused (spec 6.8 step 3): exactly at it is fine."""
    fixed = config.variant_config(PCFG, "fixed10")["risk"]
    setup = make_setup("BTC", stop_pct=0.009)
    p = risk.plan_trade(setup, fixed, COSTS, MMR["BTC"], 10)
    assert isinstance(p, Plan) and p.leverage == 10
    assert risk.plan_trade(setup, fixed, COSTS, MMR["BTC"], 9.5) == Reject("leverage", "10x is over the 9.5x limit")


def test_fixed_leverage_plans_within_the_cap_and_says_by_how_much_when_over():
    fixed = config.variant_config(PCFG, "fixed10")
    p = plan(make_setup("ETH", stop_pct=0.009), fixed)
    assert isinstance(p, Plan) and p.leverage == 10
    setup = make_setup("ETH", stop_pct=0.02)
    e = expected("long", setup.entry, setup.stops["15m"], 10, fixed["risk"], COSTS, MMR["ETH"])
    assert plan(setup, fixed) == Reject("loss_cap", f"planned loss ${e['planned_loss']:.2f} is over the $15.00 cap")
    tight = plan(make_setup("ETH", stop_pct=0.0056), fixed)                 # never moves up the ladder
    assert tight.leverage == 10


def test_fit_leverage_skips_rungs_above_the_symbol_maximum():
    setup = make_setup("BTC", stop_pct=0.0056)
    assert plan(setup).leverage == 20
    assert risk.plan_trade(setup, BASE["risk"], COSTS, MMR["BTC"], 15).leverage == 10
    assert risk.plan_trade(setup, BASE["risk"], COSTS, MMR["BTC"], 20).leverage == 20   # at the limit is fine
    r = risk.plan_trade(setup, BASE["risk"], COSTS, MMR["BTC"], 4)
    assert r.code == "leverage" and "4x limit" in r.reason


def test_maker_entry_has_no_entry_slippage_and_pays_the_maker_fee():
    setup = make_setup("ETH", stop_pct=0.009)
    p = plan(setup, maker_entry=True, spread_frac=0.001)                     # a resting limit: no spread paid
    assert p.fill == setup.entry and p.maker is True
    e = expected("long", setup.entry, setup.stops["15m"], p.leverage, BASE["risk"], COSTS, MMR["ETH"], maker=True)
    for name in ("fees_est", "planned_loss", "cost_usd", "cost_r", "qty", "liq_price"):
        assert getattr(p, name) == pytest.approx(e[name], rel=1e-12), name
    assert p.fees_est == pytest.approx(p.notional * COSTS["maker_fee"] + p.qty * p.stop_fill * COSTS["taker_fee"])
    assert p.cost_usd == pytest.approx(p.fees_est + p.qty * abs(p.stop - p.stop_fill))
    taker = plan(setup)
    assert taker.maker is False and taker.fill > setup.entry and taker.cost_usd > p.cost_usd


def test_in_event_stop_slippage_is_multiplied():
    setup = make_setup("BTC", stop_pct=0.009)
    calm, hot = plan(setup), plan(setup, in_event=True)
    ss, mult = COSTS["stop_slippage_bps"] / 1e4, COSTS["event_slip_mult"]
    assert calm.stop_fill == pytest.approx(setup.stops["15m"] * (1 - ss), rel=1e-12)
    assert hot.stop_fill == pytest.approx(setup.stops["15m"] * (1 - ss * mult), rel=1e-12)
    assert hot.fill == calm.fill                                             # entries are not event-slipped
    assert hot.planned_loss > calm.planned_loss and hot.cost_r > calm.cost_r
    e = expected("long", setup.entry, setup.stops["15m"], hot.leverage, BASE["risk"], COSTS, MMR["BTC"], in_event=True)
    assert hot.planned_loss == pytest.approx(e["planned_loss"], rel=1e-12)


def test_a_known_spread_adds_half_to_the_entry_slippage():
    for side in SIDES:
        setup = make_setup("SOL", side, stop_pct=0.009)
        p = plan(setup, spread_frac=0.0006)
        slip = COSTS["entry_slippage_bps"] / 1e4 + 0.0003
        assert p.fill == pytest.approx(setup.entry * (1 + sgn(side) * slip), rel=1e-12)
        e = expected(side, setup.entry, setup.stops["15m"], p.leverage, BASE["risk"], COSTS, MMR["SOL"], spread=0.0006)
        assert p.cost_usd == pytest.approx(e["cost_usd"], rel=1e-12)
    setup = make_setup("SOL")
    for bad in (float("nan"), float("inf"), -0.001):                        # untrusted: treated as unknown
        assert plan(setup, spread_frac=bad) == plan(setup)


def test_price_and_stop_override_the_setup():
    setup = make_setup("ETH", stop_pct=0.009)
    price = setup.entry * 1.002
    stop = price * (1 - 0.012)
    p = plan(setup, price=price, stop=stop)
    e = expected("long", price, stop, p.leverage, BASE["risk"], COSTS, MMR["ETH"])
    assert p.stop == stop and p.fill == pytest.approx(e["fill"], rel=1e-12)
    assert p.planned_loss == pytest.approx(e["planned_loss"], rel=1e-12)
    q = plan(setup, basis="5m", stop=stop)                                   # an explicit stop needs no stops["5m"]
    assert isinstance(q, Plan) and q.basis == "5m"


def test_short_plans_mirror_longs():
    for symbol in SYMBOLS:
        price = PRICES[symbol]
        lp = plan(make_setup(symbol, "long", stop_pct=0.009))
        sp = plan(make_setup(symbol, "short", stop_pct=0.009))
        assert sp.fill < price < lp.fill
        assert lp.liq_price < lp.stop_fill < lp.stop < lp.fill
        assert sp.fill < sp.stop < sp.stop_fill < sp.liq_price
        want = min(10, int(MAXLEV[symbol]))
        assert sp.leverage == lp.leverage == want
        setup = make_setup(symbol, "short", stop_pct=0.009)
        e = expected("short", price, setup.stops["15m"], want, BASE["risk"], COSTS, MMR[symbol])
        for name in ("planned_loss", "cost_usd", "liq_price", "stop_fill"):
            assert getattr(sp, name) == pytest.approx(e[name], rel=1e-12), name


def test_conviction_bands_follow_the_score():
    conv = config.variant_config(PCFG, "conviction")
    bands = conv["risk"]["risk_by_score"]
    (s1, cap1), (s2, cap2), (s3, cap3) = bands
    r = plan(make_setup(score=s1 - 0.1), conv)
    assert r.code == "band" and r.reason.startswith("score below the lowest risk band")
    for score, cap in ((s1, cap1), (s2 - 0.1, cap1), (s2, cap2), (s3 - 0.1, cap2), (s3, cap3), (100.0, cap3)):
        p = plan(make_setup(score=score, stop_pct=0.009), conv)
        assert p.cap == cap, score
    # the cap changes the rung, not the stop: a 0.9% stop is 5x at $10, 10x at $15 and 20x at $25
    assert [plan(make_setup(score=sc, stop_pct=0.009), conv).leverage for sc in (s1, s2, s3)] == [5, 10, 20]
    assert plan(make_setup(score=float("nan")), conv).code == "band"        # an unknown score buys no risk


def test_stop5m_book_allows_costs_up_to_its_cost_share():
    s5 = config.variant_config(PCFG, "stop5m")
    assert s5["risk"]["max_cost_share"] == 0.45 and s5["strategy"]["stop_basis"] == "5m"
    setup = make_setup("ETH", stop_pct=0.009, stop5m_pct=0.003)
    p = plan(setup, s5, basis="5m")
    assert isinstance(p, Plan) and p.basis == "5m"
    assert BASE["risk"]["max_cost_share"] < p.cost_r <= s5["risk"]["max_cost_share"]
    assert p.stop == setup.stops["5m"]
    assert plan(setup, BASE, basis="5m").code == "cost"


def test_fit_margin_scales_the_size_down_to_the_cap():
    rcfg = dict(BASE["risk"], size_mode="fit_margin")
    vcfg = dict(BASE, risk=rcfg)
    lev, cap = rcfg["leverage"], rcfg["max_loss_usd"]
    setup = make_setup("BTC", stop_pct=0.02)
    full = expected("long", setup.entry, setup.stops["15m"], lev, rcfg, COSTS, MMR["BTC"])
    k = cap / full["planned_loss"]
    assert 0 < k < 1
    p = plan(setup, vcfg)
    assert isinstance(p, Plan) and p.leverage == lev
    assert p.margin == pytest.approx(rcfg["margin_usd"] * k, rel=1e-12)
    for name in ("notional", "qty", "fees_est", "cost_usd"):
        assert getattr(p, name) == pytest.approx(full[name] * k, rel=1e-12), name
    assert p.planned_loss == pytest.approx(cap, rel=1e-12) and p.planned_loss <= cap
    assert p.cost_r == pytest.approx(full["cost_r"], rel=1e-12)                # costs keep their share of R
    assert p.liq_price == pytest.approx(full["liq_price"], rel=1e-12)          # same leverage, same liquidation
    assert p.notional == pytest.approx(p.margin * p.leverage, rel=1e-12)
    small = plan(make_setup("BTC", stop_pct=0.009), vcfg)                      # fits already: nothing scaled
    assert small.margin == rcfg["margin_usd"] and small.planned_loss < cap


def test_fit_margin_refuses_when_the_scaled_notional_is_too_small():
    rcfg = dict(BASE["risk"], size_mode="fit_margin")
    setup = make_setup("BTC", stop_pct=0.04)
    full = expected("long", setup.entry, setup.stops["15m"], rcfg["leverage"], rcfg, COSTS, MMR["BTC"])
    scaled = full["notional"] * (rcfg["max_loss_usd"] / full["planned_loss"])
    assert scaled < rcfg["min_notional_usd"]
    r = plan(setup, dict(BASE, risk=rcfg))
    assert r.code == "notional" and f"${scaled:,.2f}" in r.reason and "$500.00 minimum" in r.reason


def test_stop_beyond_half_way_to_liquidation():
    fixed = config.variant_config(PCFG, "fixed10")
    r = plan(make_setup("SOL", stop_pct=0.04), fixed)                       # 4% stop, liquidation 7.7% at 10x
    assert r.code == "stop" and r.reason.startswith("stop beyond half way to liquidation")
    assert isinstance(plan(make_setup("SOL", stop_pct=0.009), fixed), Plan)
    # fit_leverage: every rung is too close to liquidation, so the last rung's failure decides
    r = plan(make_setup("SOL", stop_pct=0.10))
    assert r.code == "stop" and "liquidation" in r.reason and "5x" in r.reason


def test_liq_buffer_sets_how_far_toward_liquidation_a_stop_may_sit():
    fixed = config.variant_config(PCFG, "fixed10")
    no_cap = dict(fixed["risk"], max_loss_usd=1000.0)
    setup = make_setup("SOL", stop_pct=0.03)
    assert isinstance(plan(setup, dict(fixed, risk=no_cap)), Plan)
    r = plan(setup, dict(fixed, risk=dict(no_cap, liq_buffer=3.0)))
    assert r.code == "stop" and "liquidation" in r.reason


def test_a_stop_exactly_at_the_liquidation_buffer_plans():
    """Step 4's |fill - stop| <= |fill - liq| / liq_buffer is inclusive. A 1x long with mmr 0.5 is
    liquidated only at 0, so with no costs the limit is exactly half the fill: a float boundary."""
    rcfg = dict(BASE["risk"], size_mode="fixed", leverage=1, max_loss_usd=1e6, min_notional_usd=50.0)
    ref = 128.0
    edge = ref - ref / rcfg["liq_buffer"]                                    # 64.0 with liq_buffer 2
    at = risk.plan_trade(make_setup("SOL"), rcfg, ZERO_COSTS, 0.5, 1, price=ref, stop=edge)
    assert isinstance(at, Plan) and at.liq_price == 0.0 and at.r_dist == ref / rcfg["liq_buffer"]
    wider = ref - math.nextafter(ref / rcfg["liq_buffer"], math.inf)       # the next float distance out
    beyond = risk.plan_trade(make_setup("SOL"), rcfg, ZERO_COSTS, 0.5, 1, price=ref, stop=wider)
    assert beyond.code == "stop" and beyond.reason.startswith("stop beyond half way to liquidation")


def test_notional_under_the_minimum_on_the_last_rung():
    rcfg = dict(BASE["risk"], margin_usd=80.0)
    r = risk.plan_trade(make_setup("BTC", stop_pct=0.02), rcfg, COSTS, MMR["BTC"], MAXLEV["BTC"])
    assert r == Reject("notional", "notional $400.00 is under the $500.00 minimum")


def test_plan_steps_run_in_the_spec_order():
    conv = config.variant_config(PCFG, "conviction")
    fixed_conv = dict(conv["risk"], size_mode="fixed", leverage=10)
    low = make_setup("BTC", stop_pct=-0.001, score=10.0)                     # below every band, stop above price
    assert risk.plan_trade(low, conv["risk"], COSTS, MMR["BTC"], 5, basis="5m").code == "stop"   # 1. no stop
    assert risk.plan_trade(low, fixed_conv, COSTS, MMR["BTC"], 5).code == "band"                  # 2. before 3
    hi = make_setup("BTC", stop_pct=-0.001, score=90.0)
    assert risk.plan_trade(hi, fixed_conv, COSTS, MMR["BTC"], 5).code == "leverage"               # 3. before 4
    assert risk.plan_trade(hi, conv["risk"], COSTS, MMR["BTC"], MAXLEV["BTC"]).code == "stop"     # 4. side first


def test_plan_trade_contract_errors_raise():
    with pytest.raises(ValueError):
        plan(make_setup(), basis="2h")
    with pytest.raises(ValueError):
        risk.plan_trade(make_setup(), dict(BASE["risk"], size_mode="yolo"), COSTS, MMR["BTC"], MAXLEV["BTC"])
    bad_side = make_setup()
    bad_side.side = "up"
    with pytest.raises(ValueError):
        plan(bad_side)


def test_plan_trade_is_deterministic_and_rejects_carry_skip_codes():
    setup = make_setup("ETH", stop_pct=0.009)
    assert plan(setup) == plan(setup)
    fixed = config.variant_config(PCFG, "fixed10")
    conv = config.variant_config(PCFG, "conviction")
    rejects = [plan(make_setup(), basis="5m"), plan(make_setup(score=1.0), conv), plan(make_setup("BTC", stop_pct=0.003)),
               risk.plan_trade(make_setup(), fixed["risk"], COSTS, MMR["BTC"], 5), plan(make_setup(stop_pct=0.03)),
               risk.plan_trade(make_setup(stop_pct=0.02), dict(BASE["risk"], margin_usd=80.0), COSTS, MMR["BTC"], 40)]
    setup = make_setup()
    setup.entry = None
    rejects.append(plan(setup))
    assert [r.code for r in rejects] == ["stop", "band", "cost", "leverage", "loss_cap", "notional", "price_unknown"]
    for r in rejects:
        assert isinstance(r, Reject) and r.code in SKIP_CODES and r.reason and str(r) == r.reason


# --------------------------------------------------------------------------------------------- #
# RiskGate.allow


def test_gate_allows_when_nothing_is_in_the_way():
    b = FakeBroker()
    assert gate().allow(b, make_setup("BTC"), make_plan("BTC"), T0, {}) is None
    assert b.tz_seen == [TZ]                                                  # the local day of the gate's zone
    b = FakeBroker()
    assert risk.RiskGate(BASE["risk"], "UTC").allow(b, make_setup("BTC"), make_plan("BTC"), T0, {}) is None
    assert b.tz_seen == ["UTC"]


def test_one_position_or_pending_entry_per_symbol():
    setup, p = make_setup("BTC"), make_plan("BTC")
    assert gate().allow(FakeBroker(positions=[make_position("BTC")]), setup, p, T0, {}).code == "symbol_open"
    assert gate().allow(FakeBroker(), setup, p, T0, {"BTC": make_pending("BTC")}).code == "symbol_open"
    assert gate().allow(FakeBroker(), setup, p, T0, {"BTC": make_pending("BTC", kind="close")}) is None


def test_max_open_counts_open_and_pending_entries_never_closes():
    g = gate(max_open_positions=2)
    setup, p = make_setup("BTC", "long"), make_plan("BTC", "long", 5.0)
    b = FakeBroker(positions=[make_position("ETH", "short")], risk_override={"ETH": 1.0})
    r = g.allow(b, setup, p, T0, {"SOL": make_pending("SOL", "short", 1.0)})
    assert r.code == "max_open" and "2" in r.reason
    assert g.allow(b, setup, p, T0, {"SOL": make_pending("SOL", kind="close")}) is None
    assert g.allow(b, setup, p, T0, {}) is None


def test_same_direction_counts_open_and_pending_entries():
    b = FakeBroker(positions=[make_position("ETH", "long")], risk_override={"ETH": 1.0})
    pend = {"SOL": make_pending("SOL", "long", 1.0)}
    r = gate().allow(b, make_setup("BTC", "long"), make_plan("BTC", "long", 1.0), T0, pend)
    assert r.code == "same_direction" and "longs" in r.reason
    assert gate().allow(b, make_setup("BTC", "short"), make_plan("BTC", "short", 1.0), T0, pend) is None
    assert gate().allow(b, make_setup("BTC", "long"), make_plan("BTC", "long", 1.0), T0,
                        {"SOL": make_pending("SOL", kind="close")}) is None


def test_cluster_risk_counts_open_pending_and_planned_losses_up_to_the_limit():
    limit = BASE["risk"]["cluster_risk_usd"]
    assert limit == 30.0
    b = FakeBroker(positions=[make_position("ETH", "long")], risk_override={"ETH": 10.0}, day_net=0.0)
    pend = {"SOL": make_pending("SOL", "long", 5.0)}
    g = gate(max_same_direction=3)
    assert g.allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=15.0), T0, pend) is None   # exactly 30
    r = g.allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=15.01), T0, pend)
    assert r == Reject("cluster", "longs would have $30.01 at risk together, over the $30.00 limit")
    # the other direction never counts toward this one
    b = FakeBroker(positions=[make_position("ETH", "short")], risk_override={"ETH": 20.0}, day_net=0.0)
    pend = {"SOL": make_pending("SOL", "short", 5.0)}                         # 40 if it counted, over 30
    assert gate().allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=15.0), T0, pend) is None


def test_a_riding_position_frees_its_cluster_share():
    riding = make_position("ETH", "long", entry=100.0, stop=100.6)
    assert risk.open_risk(riding, COSTS) == 0.0
    pend = {"SOL": make_pending("SOL", "long", 15.0)}
    g = gate(max_same_direction=3)
    assert g.allow(FakeBroker(positions=[riding], day_net=0.0), make_setup("BTC"), make_plan("BTC"), T0, pend) is None
    at_risk = make_position("ETH", "long", entry=100.0, stop=99.0)
    r = g.allow(FakeBroker(positions=[at_risk], day_net=0.0), make_setup("BTC"), make_plan("BTC"), T0, pend)
    assert r.code == "cluster"


def test_daily_loss_counts_realized_open_and_every_pending_entry():
    limit = BASE["risk"]["daily_loss_usd"]
    assert limit == 45.0
    b = FakeBroker(positions=[make_position("ETH", "short")], risk_override={"ETH": 10.0}, day_net=-15.0)
    pend = {"SOL": make_pending("SOL", "short", 5.0)}                        # the other side counts here too
    assert gate().allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=15.0), T0, pend) is None  # exactly -45
    r = gate().allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=15.01), T0, pend)
    assert r.code == "daily_loss" and "-$15.00 realized" in r.reason and "$45" in r.reason
    assert gate().allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=15.01), T0,
                        {"SOL": make_pending("SOL", kind="close")}) is None


def test_unknown_day_net_or_open_risk_fails_closed():
    for bad in (float("nan"), float("inf")):
        b = FakeBroker(day_net=bad)
        assert gate().allow(b, make_setup(), make_plan(), T0, {}).code == "daily_loss"
        assert gate().status(b, T0) != ""


def test_a_pending_entry_without_a_plan_counts_at_the_largest_cap():
    po = PendingOrder(kind="entry", symbol="ETH", variant="base", created_at=T0 - 5, setup=make_setup("ETH"))
    b = FakeBroker(day_net=0.0)
    assert gate().allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=15.0), T0, {"ETH": po}) is None
    assert gate().allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=15.01), T0, {"ETH": po}).code == "cluster"


def test_a_plan_less_pending_entry_counts_at_the_largest_band_cap():
    """With risk_by_score bands the largest cap the book can use is the top band's ($25 for conviction),
    not max_loss_usd: an unknown queued loss is never counted smaller than it could be."""
    conv = config.variant_config(PCFG, "conviction")["risk"]
    assert conv["max_loss_usd"] == 15.0 and max(cap for _, cap in conv["risk_by_score"]) == 25.0
    room = conv["cluster_risk_usd"] - 25.0
    po = PendingOrder(kind="entry", symbol="ETH", variant="conviction", created_at=T0 - 5, setup=make_setup("ETH"))
    g, b = risk.RiskGate(conv, TZ), FakeBroker(day_net=0.0)
    assert g.allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=room), T0, {"ETH": po}) is None
    assert g.allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=room + 0.01), T0, {"ETH": po}).code == "cluster"


def test_a_pending_entry_with_no_known_side_counts_in_both_directions():
    """A queued entry whose setup and plan are both missing has no known side: it fails closed, counting
    toward the same-direction limit and the cluster risk of longs and shorts alike."""
    po = PendingOrder(kind="entry", symbol="SOL", variant="base", created_at=T0 - 5)
    b = FakeBroker(positions=[make_position("ETH", "long")], risk_override={"ETH": 1.0}, day_net=0.0)
    r = gate().allow(b, make_setup("BTC", "long"), make_plan("BTC", "long", 1.0), T0, {"SOL": po})
    assert r.code == "same_direction"                                        # the ETH long and the sideless entry
    assert gate().allow(b, make_setup("BTC", "short"), make_plan("BTC", "short", 15.0), T0, {"SOL": po}) is None
    r = gate().allow(b, make_setup("BTC", "short"), make_plan("BTC", "short", 15.01), T0, {"SOL": po})
    assert r.code == "cluster"                                               # $15 unknown + $15.01 > $30


def test_cooldown_after_a_real_loss_on_the_same_symbol_and_side():
    minutes = BASE["risk"]["cooldown_after_loss_min"]
    cd = minutes * 60
    setup, p = make_setup("BTC", "long"), make_plan("BTC", "long", 10.0)

    def allow(*closed):
        return gate().allow(FakeBroker(closed=list(closed), day_net=0.0), setup, p, T0, {})

    r = allow(make_closed("BTC", "long", T0 - cd + 1, r=-0.25))
    assert r.code == "cooldown" and f"{minutes} min" in r.reason
    assert allow(make_closed("BTC", "long", T0 - cd, r=-1.0)) is None             # exactly the cooldown: over
    assert allow(make_closed("BTC", "long", T0 - 60, r=-0.24)) is None            # too small to count here
    assert allow(make_closed("BTC", "long", T0 - 60, r=-0.03)) is None            # a scratch never counts
    assert allow(make_closed("BTC", "short", T0 - 60, r=-1.0)) is None            # the other side
    assert allow(make_closed("ETH", "long", T0 - 60, r=-1.0)) is None             # another symbol
    assert allow(make_closed("BTC", "long", T0 - 60, r=1.2)) is None              # a win
    assert allow(make_closed("BTC", "long", T0 - 60, r=None, net=-3.0)).code == "cooldown"   # unknown R: the net
    assert allow(make_closed("BTC", "long", T0 - 60, r=None, net=2.0)) is None
    assert allow(make_closed("BTC", "long", T0 - 300, r=-1.0), make_closed("ETH", "short", T0 - 60, r=0.5)).code \
        == "cooldown"


def test_losing_streak_pause():
    n, minutes = BASE["risk"]["losing_streak_pause"]
    assert (n, minutes) == (3, 120)
    setup, p = make_setup("BTC"), make_plan("BTC", planned_loss=10.0)

    def allow(closed, now=T0):
        return gate().allow(FakeBroker(closed=closed, day_net=0.0), setup, p, now, {})

    r = allow(three_losses(T0 - 2400))
    assert r.code == "streak" and r.reason.startswith("paused after 3 losses in a row until ")
    assert allow(three_losses(T0 - 2400)[1:]) is None                               # only two
    rows = three_losses(T0 - 2400)
    with_scratch = rows[:1] + [make_closed("SOL", "long", T0 - 3000, r=0.02)] + rows[1:]
    assert allow(with_scratch).code == "streak"                                     # scratches are skipped
    with_win = rows[:1] + [make_closed("SOL", "long", T0 - 3000, r=0.5)] + rows[1:]
    assert allow(with_win) is None                                                  # a win ends the streak
    small = [make_closed("ETH", "short", T0 - 3600 + i * 600, r=-0.1) for i in range(3)]
    assert allow(small).code == "streak"                                            # any loss beyond a scratch
    assert allow(three_losses(T0 - minutes * 60)) is None                           # exactly over
    assert allow(three_losses(T0 - minutes * 60 + 60)).code == "streak"
    after = three_losses(T0 - 2400) + [make_closed("SOL", "long", T0 - 60, r=0.01)]
    r = allow(after)
    assert r.code == "streak"                                                       # the pause runs from the loss
    zone = ZoneInfo(TZ)
    until = datetime.fromtimestamp(T0 - 2400 + minutes * 60, zone)
    assert r.reason.endswith(f"until {until:%H:%M} {until.tzname()}")


def test_streak_skips_a_result_exactly_at_the_scratch_limit():
    """|R| == SCRATCH_R (0.05) is a scratch, as ClosedTrade.outcome says: it neither ends a streak as a
    win nor completes one as a loss."""
    setup, p = make_setup("BTC"), make_plan("BTC", planned_loss=10.0)

    def allow(closed):
        return gate().allow(FakeBroker(closed=closed, day_net=0.0), setup, p, T0, {})

    rows = three_losses(T0 - 2400)
    for r in (SCRATCH_R, -SCRATCH_R):
        edge = make_closed("SOL", "long", T0 - 600, r=r)
        assert edge.outcome == "scratch"
        assert allow(rows + [edge]).code == "streak"                         # not a win that ends it
        assert allow(rows[1:] + [edge]) is None                              # not the third loss


def test_rows_without_a_usable_close_time_are_ignored_not_fatal():
    """A finished position with no usable close time cannot be placed in time: the cooldown and the
    streak skip it, and it never crashes the gate or the desk line."""
    rows = three_losses(T0 - 2400)
    broken = [dataclasses.replace(make_closed("SOL", "short", T0 - 300, r=-1.0), closed_at=bad)
              for bad in (None, float("nan"), float("inf"))]
    setup, p = make_setup("BTC"), make_plan("BTC", planned_loss=10.0)
    b = FakeBroker(closed=rows[:1] + broken + rows[1:], day_net=0.0)
    assert gate().allow(b, setup, p, T0, {}).code == "streak"                # the three good losses still count
    assert gate().status(b, T0).startswith("paused after 3 losses in a row until ")
    b = FakeBroker(closed=rows[1:] + broken, day_net=0.0)
    assert gate().allow(b, setup, p, T0, {}) is None                         # two good losses: no streak
    assert gate().status(b, T0) == ""
    sol = make_setup("SOL", "short")
    assert gate().allow(FakeBroker(closed=broken, day_net=0.0), sol, make_plan("SOL", "short", 10.0), T0, {}) is None


def test_gate_checks_run_in_the_spec_order():
    """Each check is switched off in turn; the code that comes back must follow spec 6.8's order."""
    setup, p = make_setup("BTC", "long"), make_plan("BTC", "long", 15.0)
    eth, btc = make_position("ETH", "long"), make_position("BTC", "long")
    pend = {"SOL": make_pending("SOL", "long", 5.0)}
    losses = [make_closed("BTC", "long", T0 - 900, r=-1.0), make_closed("ETH", "short", T0 - 600, r=-1.0),
              make_closed("SOL", "short", T0 - 300, r=-1.0)]
    rcfg = dict(BASE["risk"], max_open_positions=2)
    steps = [("symbol_open", {}, True), ("max_open", {}, False),
             ("same_direction", {"max_open_positions": 3}, False),
             ("cluster", {"max_same_direction": 3}, False),
             ("daily_loss", {"cluster_risk_usd": 100.0}, False),
             ("cooldown", {"daily_loss_usd": 100.0}, False),
             ("streak", {"cooldown_after_loss_min": 0}, False),
             (None, {"losing_streak_pause": [3, 0]}, False)]
    for code, change, btc_open in steps:
        rcfg.update(change)
        b = FakeBroker(positions=[eth, btc] if btc_open else [eth], closed=losses,
                       risk_override={"ETH": 20.0, "BTC": 15.0}, day_net=-10.0)
        r = risk.RiskGate(rcfg, TZ).allow(b, setup, p, T0, pend)
        assert (r.code if r else None) == code, change


def test_allow_changes_nothing_it_is_given():
    b = FakeBroker(positions=[make_position("ETH", "long")], closed=three_losses(T0 - 7200))
    pend = {"SOL": make_pending("SOL", "short", 5.0)}
    before = (dict(b.positions), list(b.closed), dict(pend))
    gate().allow(b, make_setup("BTC"), make_plan("BTC"), T0, pend)
    gate().status(b, T0)
    assert (dict(b.positions), list(b.closed), dict(pend)) == before
    assert all(isinstance(n, int) and 0 < n <= 1000 for n in b.recent_n)    # a bounded read of past positions


def test_gate_rejects_an_unknown_time_zone():
    for bad in ("Mars/Olympus_Mons", "", None):
        with pytest.raises(ValueError):
            risk.RiskGate(BASE["risk"], bad)


# --------------------------------------------------------------------------------------------- #
# local days and DST (America/Los_Angeles)


def test_daily_loss_uses_the_local_day_on_spring_forward():
    """2026-03-08: 02:00 PST -> 03:00 PDT, a 23-hour local day from 08:00 UTC to 07:00 UTC on the 9th."""
    assert TZ == "America/Los_Angeles"
    setup, p = make_setup("BTC"), make_plan("BTC", planned_loss=10.0)
    loss = make_closed("ETH", "short", utc(2026, 3, 8, 7, 30), r=-2.5, r_usd=16.0)   # -$40 at 23:30 PST on the 7th
    b = FakeBroker(closed=[loss])
    assert gate().allow(b, setup, p, utc(2026, 3, 8, 7, 59), {}).code == "daily_loss"   # 23:59 PST, same day
    assert gate().allow(b, setup, p, utc(2026, 3, 8, 8, 30), {}) is None               # 00:30 PST: a new day
    late = make_closed("ETH", "short", utc(2026, 3, 9, 6, 30), r=-2.5, r_usd=16.0)   # 23:30 PDT on the 8th
    b = FakeBroker(closed=[late])
    assert gate().allow(b, setup, p, utc(2026, 3, 9, 6, 45), {}).code == "daily_loss"  # 23:45 PDT, same day
    assert gate().allow(b, setup, p, utc(2026, 3, 9, 7, 15), {}) is None               # 00:15 PDT on the 9th


def test_daily_loss_uses_the_local_day_on_fall_back():
    """2026-11-01: 02:00 PDT -> 01:00 PST, a 25-hour local day from 07:00 UTC to 08:00 UTC on the 2nd."""
    setup, p = make_setup("BTC"), make_plan("BTC", planned_loss=10.0)
    loss = make_closed("ETH", "short", utc(2026, 11, 1, 7, 30), r=-2.5, r_usd=16.0)  # -$40 at 00:30 PDT
    b = FakeBroker(closed=[loss])
    assert gate().allow(b, setup, p, utc(2026, 11, 2, 7, 45), {}).code == "daily_loss"  # 23:45 PST, 24h15m later
    assert gate().allow(b, setup, p, utc(2026, 11, 2, 8, 15), {}) is None              # 00:15 PST on the 2nd
    assert gate().status(b, utc(2026, 11, 2, 7, 45)) == ""                             # -$40 is not yet -$45


# --------------------------------------------------------------------------------------------- #
# RiskGate.status


def test_status_streak_line_reads_the_local_clock_with_pst_or_pdt():
    # spring forward: the last loss at 00:30 PST; 120 minutes later the clock reads 03:30 PDT
    last = utc(2026, 3, 8, 8, 30)
    b = FakeBroker(closed=three_losses(last), day_net=0.0)
    assert gate().status(b, last + 60) == "paused after 3 losses in a row until 03:30 PDT"
    # fall back: the last loss at 00:30 PDT; 120 minutes later is 01:30 PST
    last = utc(2026, 11, 1, 7, 30)
    b = FakeBroker(closed=three_losses(last), day_net=0.0)
    assert gate().status(b, last + 60) == "paused after 3 losses in a row until 01:30 PST"
    # an hour earlier the same wall clock had not turned yet: 01:45 PDT
    last = utc(2026, 11, 1, 6, 45)
    b = FakeBroker(closed=three_losses(last), day_net=0.0)
    assert gate().status(b, last + 3600) == "paused after 3 losses in a row until 01:45 PDT"
    # a pause that ends on the next local day names the day
    last = utc(2026, 11, 1, 6, 30)                                   # 23:30 PDT on Saturday 31 October
    b = FakeBroker(closed=three_losses(last), day_net=0.0)
    assert gate().status(b, last + 300) == "paused after 3 losses in a row until Sun 01:30 PDT"
    assert gate().status(b, last + 120 * 60) == ""                    # the pause is over


def test_status_rounds_the_end_of_the_pause_up_to_the_next_minute():
    """A loss that closed mid-minute ends its pause mid-minute too: the line names the next minute, never
    a time at which entries are still paused."""
    last = utc(2026, 6, 15, 16, 50, 30)                              # 09:50:30 PDT; the pause ends 11:50:30
    b = FakeBroker(closed=three_losses(last), day_net=0.0)
    assert gate().status(b, last + 60) == "paused after 3 losses in a row until 11:51 PDT"
    assert gate().allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=10.0), last + 7199, {}).code == "streak"
    assert gate().allow(b, make_setup("BTC"), make_plan("BTC", planned_loss=10.0), last + 7200, {}) is None


def test_status_daily_limit_line():
    b = FakeBroker(positions=[make_position("ETH")], risk_override={"ETH": 9.0}, day_net=-38.2)
    assert gate().status(b, T0) == "daily loss limit: -$38.20 realized, $9.00 at risk of $45"
    b = FakeBroker(positions=[make_position("ETH")], risk_override={"ETH": 9.0}, day_net=-36.0)
    assert gate().status(b, T0) == "daily loss limit: -$36.00 realized, $9.00 at risk of $45"   # exactly the limit
    b = FakeBroker(positions=[make_position("ETH")], risk_override={"ETH": 9.0}, day_net=-35.99)
    assert gate().status(b, T0) == ""


def test_status_lists_only_blocks_that_stop_every_entry():
    b = FakeBroker(positions=[make_position("BTC")], closed=[make_closed("ETH", "long", T0 - 60, r=-1.0)],
                   day_net=0.0)
    assert gate().status(b, T0) == ""                                 # a symbol open and a cooldown: per symbol
    b = FakeBroker(closed=three_losses(T0 - 600), day_net=-100.0)
    assert gate().status(b, T0).startswith("paused after 3 losses in a row until ")   # the streak comes first
    assert gate().status(FakeBroker(day_net=0.0), T0) == ""
