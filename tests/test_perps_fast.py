"""The 1m/5m settings of December 2026: leaders for the memes, rejection wicks, 5m swings, the fast trend
timeframes, and paper refills. Everything here is off or neutral by default, so each test turns it on."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import test_perps_features as F
import test_perps_paper as P
import test_perps_signals as S
from ctmc.perps.bars import BarStore
from ctmc.perps.config import perps_config, perps_section_config, variants
from ctmc.perps.features import build_snapshot, exit_inputs
from ctmc.perps.models import Bar
from ctmc.perps.paper import PerpsPaperBroker, paper_refills, paper_topups
from ctmc.perps.signals import passes_variant

ROOT = Path(__file__).resolve().parent.parent
FAST = {"4h": 1, "1h": 2, "15m": 3, "5m": 3, "1m": 2}


# --- shipped settings ---------------------------------------------------------------------------------

def test_the_shipped_settings_decide_every_minute_on_100_dollars_a_trade():
    p = perps_config(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")))
    assert p["decision_tf"] == "1m"
    weights = p["strategy"]["trend_weights"]
    assert weights["15m"] + weights["5m"] + weights["1m"] > weights["1h"] + weights["4h"]
    assert weights["1w"] == weights["1d"] == 0
    assert p["strategy"]["leaders"]["WIF"] == "SOL"
    for book in variants(p):
        assert book["risk"]["margin_usd"] >= 100.0, book["name"]


@pytest.mark.parametrize("strategy", [
    {"leaders": {"WIF": "WIF"}}, {"leaders": {"WIF": "NOPE"}}, {"leader_weight": 1.5}, {"reclaim_wick": 0},
    {"flip_tf": "2h"}, {"trend_weights": {"1w": 0, "1d": 0, "4h": 0, "1h": 0, "15m": 0}},
])
def test_unusable_fast_settings_are_refused(strategy):
    with pytest.raises(ValueError):
        perps_section_config({"strategy": strategy})


def test_a_refill_floor_above_the_start_is_refused():
    with pytest.raises(ValueError):
        perps_section_config({"risk": {"refill_below_usd": 1500.0}})


# --- leaders ------------------------------------------------------------------------------------------

def two_coins(leader_drift: float, *, own: str = "WIF", lead: str = "SOL", with_leader: bool = True) -> BarStore:
    """`own` on a seeded walk; `lead` moving `leader_drift` per hour in a straight line on every timeframe."""
    st = BarStore([own, lead], venue="binance")
    for i, (tf, n) in enumerate(F.FULL.items()):
        step, end = F.STEP[tf], F.SEAM // F.STEP[tf] * F.STEP[tf]
        st.seed(own, tf, F.walk(end - n * step, step, n, seed=10 + i), until=F.SEAM)
        if not with_leader:
            continue
        rows = []
        for k in range(n):
            t = end - (n - k) * step
            o, c = (100.0 + leader_drift * (x - F.SEAM) / 3600 / 100 for x in (t, t + step))
            rows.append(Bar(t, o, max(o, c) + 0.01, min(o, c) - 0.01, c, 10.0, 5.0))
        st.seed(lead, tf, rows, until=F.SEAM)
    return st


def leader_cfg(**strategy) -> dict:
    return perps_section_config({"strategy": {"leaders": {"WIF": "SOL"}, "trend_weights": {**FAST, "1w": 0, "1d": 0},
                                              **strategy}})


def shot(store: BarStore, cfg: dict):
    return build_snapshot("WIF", float(F.SEAM), store, cfg, F.baseline_for(F.SEAM), **F.inputs())


@pytest.mark.parametrize("drift, way", [(5.0, 1), (-5.0, -1)])
def test_a_follower_takes_its_leaders_share_of_the_trend(drift, way):
    st = two_coins(drift)
    own = shot(st, leader_cfg(leaders={}))
    snap = shot(st, leader_cfg(leader_weight=0.4))
    assert own.leader == {}
    assert snap.leader["symbol"] == "SOL" and snap.leader["push"] * way > 0 and snap.leader["bias"] * way > 0
    assert snap.bias == pytest.approx(0.6 * own.bias + 0.4 * snap.leader["bias"])


def test_a_leader_without_bars_leaves_the_follower_on_its_own_trend():
    st = two_coins(5.0, with_leader=False)
    assert shot(st, leader_cfg()).leader == {}
    assert shot(st, leader_cfg()).bias == shot(st, leader_cfg(leaders={})).bias


def test_a_leader_is_not_a_follower():
    st = two_coins(5.0)
    snap = build_snapshot("SOL", float(F.SEAM), st, leader_cfg(), F.baseline_for(F.SEAM), **F.inputs())
    assert snap.leader == {}


@pytest.mark.parametrize("push, blocked", [(-0.5, True), (-0.49, False), (0.9, False)])
def test_a_hard_leader_move_blocks_only_the_other_side(push, blocked):
    s = S.one(S.run(S.breakout_long(), S.snap(leader={"symbol": "BTC", "bias": 0.1, "push": push})), "long", "breakout")
    assert ("leader" in s.blockers) is blocked
    assert s.features["leader"]["push"] == push


def test_a_book_may_ignore_the_leader_blocker():
    snap = S.snap(leader={"symbol": "BTC", "bias": 0.1, "push": -2.0})
    s = S.one(S.run(S.breakout_long(), snap), "long", "breakout")
    assert passes_variant(s, snap, S.cfg(min_score=0), S.TZ).code == "leader"
    ignored = passes_variant(s, snap, S.cfg(min_score=0, ignore_blockers=["leader"]), S.TZ)
    assert ignored is None or ignored.code != "leader"


# --- wicks and 5m swings ------------------------------------------------------------------------------

def hammer(volume: float = 15.0) -> S.World:
    """b itself sweeps the Asia low 99.5 and is thrown back over it: a long lower wick, on `volume`."""
    return S.World().b(o=99.6875, h=99.75, l=99.375, c=99.7, v=volume)


def test_a_rejection_wick_on_volume_confirms_a_reclaim():
    w, s = hammer(), S.snap(price=99.7, liq={})
    assert S.one(S.run(w, s), "long", "reclaim") is None                       # off by default
    got = S.one(S.run(w, s, S.cfg(reclaim_wick=0.5)), "long", "reclaim")
    assert got is not None and got.features["wick"] == "5m"
    assert any("rejection wick on volume" in r for r in got.reasons)


def test_a_wick_without_the_volume_or_the_length_confirms_nothing():
    s = S.snap(price=99.7, liq={})
    assert S.one(S.run(hammer(14.9), s, S.cfg(reclaim_wick=0.5)), "long", "reclaim") is None
    assert S.one(S.run(hammer(), s, S.cfg(reclaim_wick=0.95)), "long", "reclaim") is None


def test_a_swept_5m_swing_low_is_a_reclaim_level_when_asked_for():
    w = S.World()
    for i, low in zip((8, 7, 6, 5, 4), (99.875, 99.8125, 99.75, 99.8125, 99.875)):
        w.d(i, o=99.9375, l=low)
    S.reclaim_long(w, sweep=99.5625, close=99.8)
    s = S.snap(price=99.8, liq=S.LIQ_LONG)
    assert S.one(S.run(w, s), "long", "reclaim") is None
    got = S.one(S.run(w, s, S.cfg(reclaim_swing_tf="5m")), "long", "reclaim")
    assert (got.level, got.level_kind) == (99.75, "swing_5m_low")


# --- trend timeframes ---------------------------------------------------------------------------------

def test_a_pullback_reads_the_configured_trend():
    trends = {**S.UP, "5m": S.TrendState("5m", -1, 0.8)}
    s = S.snap(price=S.pullback_long().rows["5m"][S.BT]["c"], trends=trends)
    assert S.one(S.run(S.pullback_long(), s), "long", "pullback") is not None
    assert S.one(S.run(S.pullback_long(), s, S.cfg(pullback_trend_tf="5m")), "long", "pullback") is None


def test_the_exit_trend_follows_flip_tf():
    st = BarStore(["SOL"], venue="binance")
    for tf, way in (("1h", 1), ("15m", -1)):
        step = F.STEP[tf]
        st.seed("SOL", tf, [Bar(F.SEAM - (300 - i) * step, 100 + way * i * 0.1, 100.2 + way * i * 0.1,
                                99.8 + way * i * 0.1, 100 + way * (i + 1) * 0.1, 5.0, 2.5) for i in range(300)],
                until=F.SEAM)
    assert exit_inputs(st, "SOL").trend_1h == 1
    assert exit_inputs(st, "SOL", pcfg=perps_section_config({"strategy": {"flip_tf": "15m"}})).trend_1h == -1


def test_a_young_coin_does_not_wait_for_a_timeframe_that_has_no_weight():
    st = F.full_store({"1d": 60})                     # about 8 weeks of history: no 1w trend yet
    def ready(cfg):
        return F.readiness(st, F.SYM, cfg, F.baseline_for(F.SEAM), now=float(F.SEAM))
    assert any(x.startswith("1w trend") for x in ready(perps_section_config({})))
    fast = perps_section_config({"strategy": {"trend_weights": {**FAST, "1w": 0, "1d": 0}}})
    assert not any(x.startswith(("1w trend", "1d trend")) for x in ready(fast))


# --- refills ------------------------------------------------------------------------------------------

def test_paper_topups_refill_only_under_the_floor():
    assert paper_topups([-100.0, -50.0], 1000.0, 850.0, 1000.0) == 0.0          # exactly at the floor
    assert paper_topups([-100.0, -50.01], 1000.0, 850.0, 1000.0) == 1000.0
    assert paper_topups([-100.0, -50.01, -900.0, -100.0], 1000.0, 850.0, 1000.0) == 2000.0
    assert paper_topups([-900.0], 1000.0, None, 1000.0) == 0.0


def test_paper_refills_say_when_the_money_was_added():
    closed = [(10.0, -100.0), (20.0, -50.01), (30.0, 40.0), (40.0, -940.0), (50.0, -100.0)]
    assert paper_refills(closed, 1000.0, 850.0, 1000.0) == [(20.0, 1000.0), (50.0, 1000.0)]
    assert paper_refills([(10.0, -2500.0)], 1000.0, 850.0, 1000.0) == [(10.0, 3000.0)]    # as many as it takes
    assert paper_refills(closed, 1000.0, None, 1000.0) == [] == paper_refills([], 1000.0, 850.0, 1000.0)


def test_a_refill_is_equity_but_never_profit_and_survives_a_restart():
    def broker(store):
        return PerpsPaperBroker("base", dict(P.COSTS), 1000.0, dict(P.MMR), store=store, clock=lambda: float(P.T0),
                                refill_below=995.0, refill_usd=1000.0)
    store = P.FakeStore()
    b, _ = P.opened("long", broker=broker(store))
    [t] = b.check_bar("BTC", P.mbar("long", P.T0, 0.0, 0.5, -3.0, -2.5), float(P.T0 + 60))
    assert t.net < -5 and b.topups == 1000.0
    assert b.realized == pytest.approx(t.net)
    assert b.free_margin() == pytest.approx(2000.0 + t.net)
    again = broker(store)
    again.restore()
    assert (again.topups, again.realized) == (b.topups, b.realized)
    assert again.free_margin() == b.free_margin()
