"""Tests for ctmc/perps/book.py (docs/PERPS_SPEC.md 6.11): the per-book pipeline the engine and the
backtester drive.

Fakes everywhere except the last sections, which use a real PerpsStore under tmp_path for recording and
restart. Every market number is made up and deterministic: BTC near 100,000 with a 15m ATR of 400, so the
base book's stop floor is 540.6 (the cost floor, 0.5406% of the price).
"""
from __future__ import annotations

import copy
import math

import pytest

from ctmc.perps import book as book_module
from ctmc.perps.book import Book, FillResult, ShadowBook, decide_all
from ctmc.perps.config import perps_section_config, variant_config
from ctmc.perps.models import SAFETY_BLOCKERS, Bar, ExitInputs, PendingOrder, Plan, Reject, Setup, Snapshot
from ctmc.perps.store import PerpsStore

PCFG = perps_section_config({})
COSTS = PCFG["costs"]
SLIP = COSTS["entry_slippage_bps"] / 1e4
STOP_SLIP = COSTS["stop_slippage_bps"] / 1e4
T0 = 1767225600                 # 2026-01-01 00:00 UTC
NOW = T0 + 15 * 60              # a decision boundary (16:15 on 31 December in Los Angeles, the desk's zone)
ATR = 400.0
XIN = ExitInputs(atr={"15m": ATR, "5m": 200.0, "1h": 800.0})


# ------------------------------------------------------------------------------------------------ helpers

class FakeStore:
    """Duck-typed store: keeps deep copies of what the Book and its broker write, holds no positions."""

    def __init__(self, kv=None):
        self.kv = copy.deepcopy(kv or {})
        self.decisions = []
        self.shadows = []
        self.meta = []
        self.writes = []

    def put(self, key, value):
        self.kv[key] = copy.deepcopy(value)

    def get(self, key, default=None):
        return copy.deepcopy(self.kv.get(key, default))

    def record_decision(self, d):
        self.decisions.append(copy.deepcopy(d))

    def record_shadow(self, o):
        self.shadows.append(copy.deepcopy(o))

    def update_trade_meta(self, trade_id, piece, meta):
        self.meta.append((trade_id, piece, copy.deepcopy(meta)))

    # what the broker calls
    def positions(self, variant=None):
        return []

    def trades(self, variant=None, since=None, until=None):
        return []

    def realized(self, variant):
        return 0.0

    def open_position(self, pos, fill):
        self.writes.append(("open", pos.symbol))

    def update_position(self, pos):
        self.writes.append(("update", pos.symbol))

    def close_position(self, trade, fill, remaining=None):
        self.writes.append(("close", trade.symbol))

    def record_funding(self, *args, **kwargs):
        self.writes.append(("funding",))


def vcfg(name="base", rename=None, **sections):
    """A book's settings: variant_config plus section overrides (a test-only book may get a new name)."""
    cfg = copy.deepcopy(variant_config(PCFG, name))
    for section, over in sections.items():
        cfg[section].update(over)
    if rename:
        cfg["name"] = rename
    return cfg


def mk_book(name="base", store=None, **sections):
    return Book(vcfg(name, **sections), PCFG, store=store if store is not None else FakeStore(),
                clock=lambda: 0.0)


def sgn(side):
    return 1 if side == "long" else -1


def mk_setup(symbol="BTC", side="long", kind="breakout", price=100_000.0, stop_d=600.0, target_d=2_000.0,
             level_d=200.0, atr=ATR, score=70.0, ts=NOW, blockers=None, tid=None, room=None, stops=None):
    """A setup the base book takes: the stop stop_d behind the price, the target target_d ahead (None =
    open sky), the broken level level_d behind the price."""
    s = sgn(side)
    stop = price - s * stop_d
    target = None if target_d is None else price + s * target_d
    level = price - s * level_d
    if room is None:
        room = {"15m": math.inf if target_d is None else target_d / stop_d}
    if stops is None:
        stops = {"15m": stop}
    return Setup(symbol=symbol, side=side, ts=ts, kind=kind,
                 trigger_id=tid or f"{symbol}:{side}:{kind}:{level}", score=score, entry=price,
                 stop=stops.get("15m"), stops=dict(stops), target=target, room_r=dict(room), level=level,
                 level_kind="pivot", atr=atr, coverage=1.0, components={"trend": 0.8, "setup": 0.6},
                 reasons=["broke the 4h high"], blockers=dict(blockers or {}),
                 features={"target_kind": "level", "stop_pct": {"15m": stop_d / price}})


def mk_snap(symbol="BTC", price=100_000.0, venue="binance", spread=None, ts=NOW):
    return Snapshot(symbol=symbol, ts=ts, price=price, venue=venue, spread_frac=spread)


def mk_bar(t, o, h, l, c, closed=True):
    return Bar(t=int(t), o=float(o), h=float(h), l=float(l), c=float(c), v=10.0, closed=closed)


def flat_bar(t, px=100_100.0):
    return mk_bar(t, px, px, px, px)


def open_long(book, setup=None, px=100_000.0, ts=NOW):
    """Queue and fill a market long at px (backtest style: the fill time is the bar's open)."""
    setup = setup or mk_setup()
    assert book.consider(setup, mk_snap(setup.symbol, setup.entry), NOW) is None
    res = book.fill_pending(setup.symbol, px, ts)
    assert len(res.opened) == 1, res
    return res.opened[0]


# ------------------------------------------------------------------------------------------------ consider

def test_book_builds_its_parts_from_the_variant_settings():
    b = mk_book("retest")
    assert b.name == "retest"
    assert b.broker.variant == "retest"
    assert b.pending == {}
    assert b.broker.positions == {}


def test_a_pass_queues_a_market_entry_and_writes_no_decision_yet():
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup()
    assert b.consider(setup, mk_snap(venue="hyperliquid"), NOW) is None
    po = b.pending["BTC"]
    assert isinstance(po, PendingOrder)
    assert (po.kind, po.symbol, po.variant, po.venue) == ("entry", "BTC", "base", "hyperliquid")
    assert po.created_at == NOW and po.expires_at == NOW + 60 and po.limit is None
    assert po.setup is setup and isinstance(po.plan, Plan)
    assert po.plan.stop == setup.stops["15m"]            # 600 is wider than the 540.6 floor: unchanged
    assert store.decisions == []                         # the outcome is not final yet
    assert store.kv["trigger_ids:base"] == {setup.trigger_id: {"ts": NOW, "outcome": "queued", "at": NOW}}


def test_a_queued_entry_reads_already_queued_until_it_fills_then_already_traded():
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup()
    assert b.consider(setup, mk_snap(), NOW) is None
    d = b.consider(mk_setup(), mk_snap(), NOW + 10)
    assert (d.code, d.reason) == ("used", "already queued an entry at this level at 16:15")
    assert "BTC" in b.pending                            # the used skip leaves the waiting entry alone
    assert len(b.fill_pending("BTC", 100_000.0, NOW + 55).opened) == 1           # filled at 16:15:55
    assert store.kv["trigger_ids:base"] == {setup.trigger_id: {"ts": NOW, "outcome": "enter", "at": NOW + 55}}
    d = b.consider(mk_setup(), mk_snap(), NOW + 300)
    assert (d.code, d.reason) == ("used", "already traded this level at 16:15")


def test_each_outcome_keeps_its_own_time():
    """The row's "ts" stays the decision (the TTL and pruning count from it); "at" is when the outcome
    happened, which the used sentence tells."""
    store = FakeStore()
    b = mk_book(store=store, strategy={"entry_mode": "retest", "retest_minutes": 30})
    setup = mk_setup()
    assert b.consider(setup, mk_snap(price=100_300.0), NOW) is None             # a retest limit at the level
    assert b.pending["BTC"].limit is not None
    (d,) = b.expire_pending(NOW + 30 * 60)
    assert d.code == "expired"
    assert store.kv["trigger_ids:base"][setup.trigger_id] == {"ts": NOW, "outcome": "expired", "at": NOW + 1800}
    again = b.consider(mk_setup(), mk_snap(), NOW + 1860)
    assert again.reason == "already skipped this level at 16:45 (expired)"


def test_an_id_already_used_is_skipped_as_used():
    # the entry was queued, then dropped at a shutdown: the id stays used and says so
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup()
    b.consider(setup, mk_snap(), NOW)
    b.drop_pending(NOW + 1)
    d = b.consider(mk_setup(), mk_snap(), NOW + 900)
    assert (d.action, d.code, d.reason) == ("skip", "used", "already skipped this level at 16:15 (shutdown)")
    assert d.trigger_id == setup.trigger_id and d.side == "long" and d.kind == "breakout"
    assert store.decisions[-1] == d


def test_a_used_id_whose_entry_filled_reads_already_traded():
    b = mk_book()
    open_long(b)
    d = b.consider(mk_setup(), mk_snap(), NOW + 300)
    assert (d.code, d.reason) == ("used", "already traded this level at 16:15")


def test_a_used_id_names_the_earlier_skip_and_its_local_time():
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup(score=50.0)
    assert b.consider(setup, mk_snap(), NOW).code == "score"
    assert store.kv["trigger_ids:base"] == {setup.trigger_id: {"ts": NOW, "outcome": "score", "at": NOW}}
    d = b.consider(mk_setup(), mk_snap(), NOW + 300)     # 00:15 UTC is 16:15 in Los Angeles
    assert (d.code, d.reason) == ("used", "already skipped this level at 16:15 (score)")


def test_the_used_sentence_tells_the_time_in_the_desk_timezone():
    pcfg = copy.deepcopy(PCFG)
    pcfg["timezone"] = "UTC"
    b = Book(vcfg(), pcfg, store=FakeStore(), clock=lambda: 0.0)
    b.consider(mk_setup(score=50.0), mk_snap(), NOW)
    assert b.consider(mk_setup(), mk_snap(), NOW + 300).reason == "already skipped this level at 00:15 (score)"


@pytest.mark.parametrize("blockers,price,room,code", [
    ({"event": "CPI release in 10 minutes"}, 100_000.0, None, "event"),
    ({"stale": "prices are 3 minutes old"}, 100_000.0, None, "stale"),
    ({"no_stop": "no stop could be placed"}, 100_000.0, None, "no_stop"),
    ({"cascade": "liquidation cascade in progress: wait for it to settle"}, 100_000.0, None, "cascade"),
    ({}, None, None, "price_unknown"),
    ({}, 100_000.0, {"15m": None}, "room_unknown"),
])
def test_a_safety_skip_is_journaled_but_leaves_the_level_free(blockers, price, room, code):
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup(blockers=blockers, room=room)
    d = b.consider(setup, mk_snap(price=price), NOW)
    assert (d.action, d.code, d.plan, d.trigger_id) == ("skip", code, None, setup.trigger_id)
    assert store.decisions == [d]
    assert not b.used(setup.trigger_id, NOW) and "trigger_ids:base" not in store.kv
    assert b.consider(mk_setup(), mk_snap(), NOW + 300) is None      # once it clears, the level can trade


@pytest.mark.parametrize("end,code", [("expire", "expired"), ("move", "moved"), ("drop", "shutdown"),
                                      ("margin", "margin")])
def test_an_entry_that_never_fills_keeps_its_id_used_and_its_row_names_the_skip(end, code):
    store = FakeStore()
    b = mk_book(store=store, risk={"starting_equity": 50.0} if end == "margin" else {})
    setup = mk_setup()
    assert b.consider(setup, mk_snap(), NOW) is None
    if end == "expire":
        (d,) = b.expire_pending(NOW + 60)
    elif end == "move":
        (d,) = b.fill_pending("BTC", 100_700.0, NOW + 1).decisions
    elif end == "drop":
        (d,) = b.drop_pending(NOW + 1)
    else:
        (d,) = b.fill_pending("BTC", 100_000.0, NOW + 1).decisions
    assert d.code == code
    at = NOW + 60 if end == "expire" else NOW + 1                            # when the entry ended
    assert store.kv["trigger_ids:base"] == {setup.trigger_id: {"ts": NOW, "outcome": code, "at": at}}
    again = b.consider(mk_setup(), mk_snap(), NOW + 300)
    minute = "16:16" if end == "expire" else "16:15"
    assert (again.code, again.reason) == ("used", f"already skipped this level at {minute} ({code})")


def test_the_decision_plan_is_sized_from_the_snapshot_price():
    # plan_trade is given price=snap.price, so a setup whose entry is another price never sizes from it
    b = mk_book()
    assert b.consider(mk_setup(price=100_000.0), mk_snap(price=100_050.0), NOW) is None
    plan = b.pending["BTC"].plan
    assert plan.fill == pytest.approx(100_050.0 * (1 + SLIP))
    assert plan.stop == 99_400.0                          # 650 from the price: wider than the floor, unchanged


def test_a_filter_failure_skips_with_its_code_and_uses_up_the_id():
    b = mk_book()
    d = b.consider(mk_setup(score=50.0), mk_snap(), NOW)
    assert (d.action, d.code) == ("skip", "score")
    assert d.reason == "score 50.0 is below 60"
    assert b.used(mk_setup().trigger_id, NOW + 1)
    assert b.consider(mk_setup(score=90.0), mk_snap(), NOW + 1).code == "used"


def test_an_event_window_setup_is_never_planned():
    b = mk_book()
    setup = mk_setup(blockers={"event": "CPI release in 10 minutes"})
    d = b.consider(setup, mk_snap(), NOW)
    assert (d.code, d.reason, d.plan) == ("event", "CPI release in 10 minutes", None)
    assert b.pending == {}
    assert not b.used(setup.trigger_id, NOW)              # a safety skip: the level stays free


def test_an_unknown_stop_floor_is_a_stop_skip():
    b = mk_book()
    d = b.consider(mk_setup(atr=None), mk_snap(), NOW)    # the 15m floor needs ATR(15m)
    assert d.code == "stop"
    assert d.plan is None
    assert b.used(mk_setup().trigger_id, NOW)             # not a safety blocker: the id is used up


def test_an_unknown_price_is_a_price_skip():
    b = mk_book()
    d = b.consider(mk_setup(), mk_snap(price=None), NOW)
    assert d.code == "price_unknown"
    assert not b.used(mk_setup().trigger_id, NOW)


def test_a_widened_stop_rechecks_the_room_from_the_widened_stop():
    # 300 from the price: 3.3R to the target as given, 1.85R once widened to the 540.6 floor
    d = mk_book().consider(mk_setup(stop_d=300.0, target_d=1_000.0), mk_snap(), NOW)
    assert d.code == "room"
    assert d.reason.startswith("only 1.8R of room")


def test_a_widened_stop_with_room_is_planned_with_the_widened_stop():
    b = mk_book()
    assert b.consider(mk_setup(stop_d=300.0, target_d=2_000.0), mk_snap(), NOW) is None
    plan = b.pending["BTC"].plan
    assert plan.stop < 100_000.0 - 300.0
    assert 100_000.0 - plan.stop == pytest.approx(540.6, abs=1e-6)


def test_an_open_sky_target_passes_the_room_recheck():
    b = mk_book()
    assert b.consider(mk_setup(stop_d=300.0, target_d=None), mk_snap(), NOW) is None


def test_a_plan_refusal_skips_with_the_plan_code():
    d = mk_book().consider(mk_setup(stop_d=5_000.0, target_d=15_000.0), mk_snap(), NOW)
    assert d.code == "loss_cap"
    assert "$15" in d.reason


def test_a_gate_refusal_skips_and_still_uses_up_the_id():
    b = mk_book()
    assert b.consider(mk_setup(), mk_snap(), NOW) is None
    other = mk_setup(kind="pullback", tid="BTC:long:pullback:99500.0")
    d = b.consider(other, mk_snap(), NOW)
    assert (d.code, d.reason) == ("symbol_open", "BTC already has an entry waiting to fill")
    assert b.used(other.trigger_id, NOW)


def test_the_gate_counts_pending_entries_against_the_slots():
    b = mk_book(risk={"max_open_positions": 2})
    assert b.consider(mk_setup(), mk_snap(), NOW) is None
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    assert b.consider(eth, mk_snap("ETH", 3_000.0), NOW) is None
    sol = mk_setup("SOL", price=150.0, stop_d=1.5, target_d=4.5, atr=0.6, level_d=0.3)
    assert b.consider(sol, mk_snap("SOL", 150.0), NOW).code == "max_open"


def test_a_coin_without_margin_settings_is_skipped_leverage():
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup(symbol="XYZ")
    d = b.consider(setup, mk_snap("XYZ"), NOW)
    assert (d.code, d.reason) == ("leverage", "no maintenance margin or leverage limit is set for XYZ")
    assert b.pending == {} and b.used(setup.trigger_id, NOW)


def test_a_symbol_mismatch_between_setup_and_snapshot_is_a_caller_bug():
    with pytest.raises(ValueError):
        mk_book().consider(mk_setup(), mk_snap("ETH", 3_000.0), NOW)


# ------------------------------------------------------------------------------------------------ entry modes

def test_retest_mode_queues_a_limit_at_the_broken_level():
    b = mk_book("retest")
    setup = mk_setup()
    assert b.consider(setup, mk_snap(), NOW) is None
    po = b.pending["BTC"]
    assert po.limit == setup.level == 99_800.0
    assert po.expires_at == NOW + 30 * 60


def test_retest_mode_enters_other_kinds_at_market():
    b = mk_book("retest")
    assert b.consider(mk_setup(kind="pullback"), mk_snap(), NOW) is None
    assert b.pending["BTC"].limit is None and b.pending["BTC"].expires_at == NOW + 60


def test_retest_mode_enters_at_market_when_the_price_is_already_through_the_level():
    b = mk_book("retest")
    setup = mk_setup()
    assert b.consider(setup, mk_snap(price=99_790.0), NOW) is None     # long, last price below L
    assert b.pending["BTC"].limit is None


def test_retest_mode_keeps_the_limit_when_the_price_sits_exactly_on_the_level():
    b = mk_book("retest")
    setup = mk_setup(price=99_800.0, level_d=0.0, stop_d=600.0, target_d=2_200.0)
    assert b.consider(setup, mk_snap(price=99_800.0), NOW) is None
    assert b.pending["BTC"].limit == 99_800.0


# ------------------------------------------------------------------------------------------------ market fills

def test_a_market_entry_fills_at_the_next_price_and_writes_one_enter_decision():
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup()
    b.consider(setup, mk_snap(venue="binance"), NOW)
    assert b.fill_pending("BTC", 99_990.0, NOW - 1) == FillResult([], [], [])     # a trade before the decision
    res = b.fill_pending("BTC", 100_010.0, NOW + 2, in_event=True)
    assert isinstance(res, FillResult)
    (pos,) = res.opened
    (d,) = res.decisions
    assert res.closed == []
    assert pos.entry == pytest.approx(100_010.0 * (1 + SLIP))
    assert pos.opened_at == NOW + 2 and pos.venue == "binance"
    assert (d.action, d.code, d.trigger_id) == ("enter", "", setup.trigger_id)
    assert d.plan.fill == pos.entry
    assert d.plan.stop_fill == pytest.approx(d.plan.stop * (1 - STOP_SLIP))   # never planned in_event
    assert store.decisions == [d]
    assert b.pending == {}


def test_a_market_fill_widens_the_stop_from_the_fill_price():
    b = mk_book()
    b.consider(mk_setup(stop_d=560.0, target_d=2_500.0), mk_snap(), NOW)   # 560 >= the 540.6 floor here
    assert b.pending["BTC"].plan.stop == 99_440.0
    res = b.fill_pending("BTC", 99_950.0, NOW + 1)                        # only 510 left from this price
    (pos,) = res.opened
    assert 99_950.0 - pos.stop == pytest.approx(0.005406 * 99_950.0, abs=1e-6)
    assert res.decisions[0].plan.stop == pos.stop


def test_a_market_fill_without_room_from_the_fill_is_moved():
    store = FakeStore()
    b = mk_book(store=store)
    b.consider(mk_setup(), mk_snap(), NOW)
    res = b.fill_pending("BTC", 100_700.0, NOW + 1)        # 1.0R left to the target from the fill
    (d,) = res.decisions
    assert (d.action, d.code, d.reason) == ("skip", "moved", "price moved away")
    assert res.opened == [] and b.pending == {} and b.broker.positions == {}
    assert store.decisions == [d]


def test_a_market_fill_already_past_the_target_is_moved():
    b = mk_book()
    b.consider(mk_setup(), mk_snap(), NOW)
    assert b.fill_pending("BTC", 102_100.0, NOW + 1).decisions[0].code == "moved"   # plans at 5x


def test_a_market_fill_whose_floor_became_unknown_is_moved():
    b = mk_book()
    b.consider(mk_setup(), mk_snap(), NOW)
    b.pending["BTC"].setup.atr = None
    assert b.fill_pending("BTC", 100_000.0, NOW + 1).decisions[0].code == "moved"


def test_an_entry_never_fills_at_or_after_its_expiry():
    b = mk_book()
    b.consider(mk_setup(), mk_snap(), NOW)
    res = b.fill_pending("BTC", 100_000.0, NOW + 60)
    assert res == FillResult([], [], [])
    assert "BTC" in b.pending                       # expire_pending journals it
    (d,) = b.expire_pending(NOW + 60)
    assert (d.code, d.reason) == ("expired", "no trade within 60 s")


def test_the_broker_refusing_the_margin_is_the_skip_decision():
    b = mk_book(risk={"starting_equity": 50.0})
    b.consider(mk_setup(), mk_snap(), NOW)
    (d,) = b.fill_pending("BTC", 100_000.0, NOW + 1).decisions
    assert d.code == "margin" and "free margin" in d.reason


def test_a_fill_runs_the_risk_gate_again_with_the_books_other_waiting_entries():
    store = FakeStore()
    b = mk_book(store=store)
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    assert b.consider(mk_setup(), mk_snap(), NOW) is None
    assert b.consider(eth, mk_snap("ETH", 3_000.0), NOW) is None
    calls = []

    def allow(broker, setup, plan, now, pending):
        calls.append((setup.symbol, plan, now, sorted(pending)))
        return Reject("daily_loss", "daily loss limit: the day is already too far down")

    b.gate.allow = allow
    res = b.fill_pending("BTC", 100_010.0, NOW + 2)
    ((symbol, plan, now, pending),) = calls
    assert (symbol, now, pending) == ("BTC", NOW + 2, ["ETH"])     # its own order is out, the other counts
    assert plan.fill == pytest.approx(100_010.0 * (1 + SLIP))      # the plan re-made at the fill price
    (d,) = res.decisions
    assert (d.action, d.code, d.reason) == ("skip", "daily_loss", "daily loss limit: the day is already too far down")
    assert res.opened == [] and "BTC" not in b.broker.positions and "BTC" not in b.pending
    assert store.decisions == [d] and b.pending["ETH"].kind == "entry"
    assert store.kv["trigger_ids:base"][mk_setup().trigger_id] == {"ts": NOW, "outcome": "daily_loss", "at": NOW + 2}


def test_a_loss_between_the_decision_and_the_fill_can_stop_the_entry():
    # the gate passed at the decision; an ETH liquidation before the BTC fill takes the day past the limit
    b = mk_book()
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    assert b.consider(eth, mk_snap("ETH", 3_000.0), NOW) is None
    (held,) = b.fill_pending("ETH", 3_000.0, NOW).opened
    assert b.consider(mk_setup(), mk_snap(), NOW) is None
    (liq,) = b.on_mark("ETH", held.liq_price - 1.0, NOW + 10)
    assert liq.reason == "liquidation" and liq.net < -45.0
    (d,) = b.fill_pending("BTC", 100_000.0, NOW + 20).decisions
    assert d.code == "daily_loss" and d.reason.startswith("daily loss limit")
    assert b.broker.positions == {} and b.pending == {}


def test_an_unusable_price_fills_nothing_and_keeps_the_order():
    b = mk_book()
    b.consider(mk_setup(), mk_snap(), NOW)
    assert b.fill_pending("BTC", float("nan"), NOW + 1) == FillResult([], [], [])
    assert b.fill_pending("BTC", -5.0, NOW + 1) == FillResult([], [], [])
    assert "BTC" in b.pending


def test_a_symbol_without_a_pending_order_fills_nothing():
    assert mk_book().fill_pending("ETH", 3_000.0, NOW) == FillResult([], [], [])


# ------------------------------------------------------------------------------------------------ retest fills

def test_a_retest_bar_that_does_not_trade_through_the_limit_does_not_fill():
    b = mk_book("retest")
    b.consider(mk_setup(), mk_snap(), NOW)
    bar = mk_bar(NOW, 99_950, 100_000, 99_800, 99_900)          # touches 99,800, never below it
    assert b.fill_pending("BTC", bar.o, NOW, bar=bar) == FillResult([], [], [])
    assert b.pending["BTC"].limit == 99_800.0


def test_a_retest_bar_through_the_limit_fills_at_the_limit_as_maker():
    store = FakeStore()
    b = mk_book("retest", store=store)
    b.consider(mk_setup(), mk_snap(), NOW)
    bar = mk_bar(NOW + 60, 99_950, 99_990, 99_700, 99_900)
    res = b.fill_pending("BTC", bar.o, NOW + 60, bar=bar)
    (pos,) = res.opened
    (d,) = res.decisions
    assert pos.entry == 99_800.0 and d.plan.maker is True and d.plan.fill == 99_800.0
    assert pos.fees_paid == pytest.approx(d.plan.notional * COSTS["maker_fee"])
    # retest low 99,700 - 0.25 x 400 = 99,600 is tighter than the setup's 99,400; then widened to the floor
    assert 99_800.0 - pos.stop == pytest.approx(0.005406 * 99_800.0, abs=1e-6)
    assert store.decisions == [d]


def test_a_retest_bar_that_opens_through_the_limit_fills_at_its_open():
    b = mk_book("retest")
    b.consider(mk_setup(), mk_snap(), NOW)
    bar = mk_bar(NOW + 60, 99_750, 99_780, 99_700, 99_760)
    (pos,) = b.fill_pending("BTC", bar.o, NOW + 60, bar=bar).opened
    assert pos.entry == 99_750.0


def test_a_deep_retest_low_sets_the_stop():
    b = mk_book("retest")
    b.consider(mk_setup(), mk_snap(), NOW)
    bar = mk_bar(NOW + 60, 99_950, 99_990, 99_250, 99_500)
    (pos,) = b.fill_pending("BTC", bar.o, NOW + 60, bar=bar).opened
    assert pos.stop == pytest.approx(99_250.0 - 0.25 * ATR)      # wider than 99,400 and than the floor


def test_a_live_retest_fills_at_the_limit_with_the_lowest_trade_as_the_retest_low():
    b = mk_book("retest")
    b.consider(mk_setup(), mk_snap(), NOW)
    assert b.fill_pending("BTC", 99_900.0, NOW + 5).opened == []
    assert b.fill_pending("BTC", 99_800.0, NOW + 6).opened == []      # at the limit is not through
    (pos,) = b.fill_pending("BTC", 99_200.0, NOW + 7).opened
    assert pos.entry == 99_800.0
    assert pos.stop == pytest.approx(99_200.0 - 0.25 * ATR)


def test_a_short_retest_mirrors_the_long_one():
    b = mk_book("retest")
    setup = mk_setup(side="short")
    assert b.consider(setup, mk_snap(), NOW) is None
    assert b.pending["BTC"].limit == 100_200.0
    bar = mk_bar(NOW + 60, 100_050, 100_300, 100_000, 100_100)
    (pos,) = b.fill_pending("BTC", bar.o, NOW + 60, bar=bar).opened
    assert pos.entry == 100_200.0 and pos.side == "short"
    assert pos.stop - 100_200.0 == pytest.approx(0.005406 * 100_200.0, abs=1e-6)


def test_a_retest_limit_never_fills_at_its_expiry():
    b = mk_book("retest")
    b.consider(mk_setup(), mk_snap(), NOW)
    end = NOW + 30 * 60
    bar = mk_bar(end, 99_950, 99_990, 99_700, 99_900)
    assert b.fill_pending("BTC", bar.o, end, bar=bar) == FillResult([], [], [])
    (d,) = b.expire_pending(end)
    assert (d.code, d.reason) == ("expired", "no retest within 30 min")
    assert b.pending == {}


def test_a_retest_one_minute_before_expiry_still_fills():
    b = mk_book("retest")
    b.consider(mk_setup(), mk_snap(), NOW)
    t = NOW + 29 * 60
    bar = mk_bar(t, 99_950, 99_990, 99_700, 99_900)
    assert len(b.fill_pending("BTC", bar.o, t, bar=bar).opened) == 1


def test_a_retest_without_an_atr_is_moved():
    b = mk_book("retest")
    b.consider(mk_setup(), mk_snap(), NOW)
    b.pending["BTC"].setup.atr = None
    bar = mk_bar(NOW + 60, 99_950, 99_990, 99_700, 99_900)
    assert b.fill_pending("BTC", bar.o, NOW + 60, bar=bar).decisions[0].code == "moved"


def test_a_retest_ignores_a_bar_it_cannot_trust_and_goes_by_the_price():
    b = mk_book("retest")
    b.consider(mk_setup(), mk_snap(), NOW)
    bad = mk_bar(NOW + 60, 99_900, 99_950, 99_700, 99_960)       # a high below the close: not a real bar
    assert b.fill_pending("BTC", bad.o, NOW + 60, bar=bad) == FillResult([], [], [])
    assert b.pending["BTC"].limit == 99_800.0
    bar = mk_bar(NOW + 120, 99_950, 99_990, 99_700, 99_900)
    (pos,) = b.fill_pending("BTC", bar.o, NOW + 120, bar=bar).opened
    assert pos.entry == 99_800.0


# ------------------------------------------------------------------------------------------------ closes

def time_bar(pos, px=100_100.0):
    """The first bar whose close reaches the 4 h maximum hold."""
    return flat_bar(pos.opened_at + 4 * 3600 - 60, px)


def test_an_exit_close_is_queued_and_fills_at_the_next_price_with_slippage():
    b = mk_book()
    pos = open_long(b)
    bar = time_bar(pos)
    assert b.on_bar_1m("BTC", bar, XIN) == []
    po = b.pending["BTC"]
    assert (po.kind, po.reason, po.fraction, po.created_at) == ("close", "time", 1.0, bar.t + 60)
    assert b.fill_pending("BTC", 100_150.0, bar.t + 59) == FillResult([], [], [])   # from before the ask
    res = b.fill_pending("BTC", 100_200.0, bar.t + 61)
    (trade,) = res.closed
    assert res.decisions == [] and res.opened == []
    assert trade.reason == "time" and trade.exit == pytest.approx(100_200.0 * (1 - SLIP))
    assert b.broker.positions == {} and b.pending == {}


def test_a_close_with_a_known_spread_pays_half_of_it_too():
    b = mk_book()
    pos = open_long(b)
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    (trade,) = b.fill_pending("BTC", 100_200.0, pos.opened_at + 4 * 3600 + 1, spread_frac=0.0004).closed
    assert trade.exit == pytest.approx(100_200.0 * (1 - SLIP - 0.0002))


def test_a_short_close_moves_the_price_up():
    b = mk_book()
    setup = mk_setup(side="short")
    b.consider(setup, mk_snap(), NOW)
    (pos,) = b.fill_pending("BTC", 100_000.0, NOW).opened
    b.on_bar_1m("BTC", time_bar(pos, 99_900.0), XIN)
    (trade,) = b.fill_pending("BTC", 99_800.0, pos.opened_at + 4 * 3600 + 1).closed
    assert trade.exit == pytest.approx(99_800.0 * (1 + SLIP))


def test_a_close_for_a_vanished_position_is_dropped_without_a_fill_or_decision():
    store = FakeStore()
    b = mk_book(store=store)
    pos = open_long(b)
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    assert b.on_mark("BTC", pos.liq_price - 1.0, pos.opened_at + 4 * 3600 + 1)[0].reason == "liquidation"
    before = len(store.decisions)
    assert b.fill_pending("BTC", 95_000.0, pos.opened_at + 4 * 3600 + 2) == FillResult([], [], [])
    assert b.pending == {} and len(store.decisions) == before


def test_a_second_close_while_one_is_pending_is_ignored():
    b = mk_book()
    pos = open_long(b)
    first = time_bar(pos)
    b.on_bar_1m("BTC", first, XIN)
    b.on_bar_1m("BTC", flat_bar(first.t + 60), XIN)
    po = b.pending["BTC"]
    assert po.created_at == first.t + 60 and po.reason == "time"


def test_a_close_filling_inside_an_event_window_pays_the_event_slippage():
    mult = COSTS["event_slip_mult"]
    b = mk_book()
    pos = open_long(b)
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    end = pos.opened_at + 4 * 3600
    (trade,) = b.fill_pending("BTC", 100_200.0, end + 1, spread_frac=0.0004, in_event=True).closed
    assert trade.exit == pytest.approx(100_200.0 * (1 - SLIP * mult - 0.0002))   # half the spread is not scaled
    short = mk_book()
    short.consider(mk_setup(side="short"), mk_snap(), NOW)
    (held,) = short.fill_pending("BTC", 100_000.0, NOW).opened
    short.on_bar_1m("BTC", time_bar(held, 99_900.0), XIN)
    (trade,) = short.fill_pending("BTC", 99_800.0, held.opened_at + 4 * 3600 + 1, in_event=True).closed
    assert trade.exit == pytest.approx(99_800.0 * (1 + SLIP * mult))


@pytest.mark.parametrize("where", ["gate", "broker"])
def test_a_fill_that_raises_journals_the_entry_as_shutdown_and_re_raises(where):
    """The order leaves `pending` first; if the gate or the broker raises, the entry is never lost
    silently: it is journaled as skip `shutdown` (its id stays used) and the error reaches the caller."""
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup()
    assert b.consider(setup, mk_snap(), NOW) is None

    def boom(*args, **kwargs):
        raise RuntimeError("x" * 500)

    if where == "gate":
        b.gate.allow = boom
    else:
        b.broker.open = boom
    with pytest.raises(RuntimeError):
        b.fill_pending("BTC", 100_000.0, NOW + 5)
    assert b.pending == {} and b.broker.positions == {}
    (d,) = store.decisions
    assert (d.action, d.code, d.ts, d.trigger_id) == ("skip", "shutdown", NOW + 5, setup.trigger_id)
    assert d.reason == "the fill raised an error before the order opened (RuntimeError: " + "x" * 200 + ")"
    assert store.kv["trigger_ids:base"][setup.trigger_id] == {"ts": NOW, "outcome": "shutdown", "at": NOW + 5}
    assert b.fill_pending("BTC", 100_000.0, NOW + 6) == FillResult([], [], [])      # nothing left to fill
    again = b.consider(mk_setup(), mk_snap(), NOW + 300)
    assert (again.code, again.reason) == ("used", "already skipped this level at 16:15 (shutdown)")


def test_a_fill_interrupted_by_a_base_exception_keeps_no_order_and_journals_nothing():
    """Only an Exception is journaled: a cancellation or KeyboardInterrupt goes straight on."""
    store = FakeStore()
    b = mk_book(store=store)
    assert b.consider(mk_setup(), mk_snap(), NOW) is None

    def cancelled(*args, **kwargs):
        raise KeyboardInterrupt

    b.broker.open = cancelled
    with pytest.raises(KeyboardInterrupt):
        b.fill_pending("BTC", 100_000.0, NOW + 5)
    assert b.pending == {} and store.decisions == []


# ------------------------------------------------------------------------------------------------ close now

def test_close_now_fills_at_the_price_moved_against_the_position_with_the_taker_fee():
    store = FakeStore()
    b = mk_book(store=store)
    pos = open_long(b)
    qty, entry_fees, before = pos.qty, pos.fees_paid, len(store.decisions)
    (trade,) = b.close("BTC", 100_200.0, NOW + 120, "manual", spread_frac=0.0004)
    exit_px = 100_200.0 * (1 - SLIP - 0.0002)
    assert (trade.reason, trade.closed_at, trade.qty, trade.partial) == ("manual", NOW + 120, qty, False)
    assert trade.exit == pytest.approx(exit_px)
    assert trade.fees == pytest.approx(entry_fees + qty * exit_px * COSTS["taker_fee"])
    assert b.broker.positions == {} and store.writes[-1] == ("close", "BTC")
    assert len(store.decisions) == before                 # a close is a trade, not a Decision


def test_close_now_moves_a_short_fill_up():
    b = mk_book()
    b.consider(mk_setup(side="short"), mk_snap(), NOW)
    b.fill_pending("BTC", 100_000.0, NOW)
    (trade,) = b.close("BTC", 99_800.0, NOW + 120, "end_of_data")
    assert trade.reason == "end_of_data" and trade.exit == pytest.approx(99_800.0 * (1 + SLIP))


def test_a_gap_that_cannot_be_replayed_closes_risk_off_with_its_meta():
    b = mk_book()
    open_long(b)
    (trade,) = b.close("BTC", 99_000.0, NOW + 600, "risk_off", meta={"gap_unreplayable": True})
    assert trade.reason == "risk_off" and trade.meta["gap_unreplayable"] is True
    assert trade.exit == pytest.approx(99_000.0 * (1 - SLIP))


def test_close_now_without_a_position_does_nothing():
    store = FakeStore()
    b = mk_book(store=store)
    assert b.close("BTC", 100_000.0, NOW, "manual") == []
    assert b.close("BTC", None, NOW, "end_of_data") == []          # no position: the price is not needed
    assert store.decisions == [] and store.writes == [] and store.kv == {}


def test_close_now_drops_the_waiting_close_and_leaves_waiting_entries():
    b = mk_book()
    pos = open_long(b)
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    assert b.pending["BTC"].kind == "close"
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    assert b.consider(eth, mk_snap("ETH", 3_000.0), NOW) is None
    end = pos.opened_at + 4 * 3600
    (trade,) = b.close("BTC", 100_200.0, end + 5, "manual")
    assert trade.reason == "manual"
    assert set(b.pending) == {"ETH"} and b.pending["ETH"].kind == "entry"
    assert b.fill_pending("BTC", 100_300.0, end + 6) == FillResult([], [], [])   # nothing left to fill


def test_close_now_drops_a_close_left_waiting_for_a_vanished_position():
    b = mk_book()
    pos = open_long(b)
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    end = pos.opened_at + 4 * 3600
    b.on_mark("BTC", pos.liq_price - 1.0, end + 1)
    assert b.close("BTC", 95_000.0, end + 2, "end_of_data") == [] and b.pending == {}


@pytest.mark.parametrize("reason", ["time", "event", "stop_initial", "liquidation", "partial", "nonsense"])
def test_close_now_takes_only_its_three_reasons(reason):
    b = mk_book()
    open_long(b)
    with pytest.raises(ValueError):
        b.close("BTC", 100_000.0, NOW + 60, reason)
    assert "BTC" in b.broker.positions


@pytest.mark.parametrize("px,ts", [(None, NOW + 60), (-1.0, NOW + 60), (float("nan"), NOW + 60),
                                   (100_000.0, float("nan")), (100_000.0, None)])
def test_close_now_refuses_an_unusable_price_or_time(px, ts):
    b = mk_book()
    open_long(b)
    with pytest.raises(ValueError):
        b.close("BTC", px, ts, "manual")
    assert "BTC" in b.broker.positions


def test_close_now_refuses_meta_that_is_not_a_mapping_and_keeps_the_waiting_close():
    b = mk_book()
    pos = open_long(b)
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    with pytest.raises(ValueError):
        b.close("BTC", 100_000.0, pos.opened_at + 4 * 3600 + 1, "risk_off", meta=["gap_unreplayable"])
    assert "BTC" in b.broker.positions and b.pending["BTC"].kind == "close"


def test_close_now_keeps_the_position_and_its_waiting_close_when_the_store_fails():
    class Failing(FakeStore):
        def close_position(self, trade, fill, remaining=None):
            raise OSError("disk full")

    b = mk_book(store=Failing())
    pos = open_long(b)
    qty, end = pos.qty, pos.opened_at + 4 * 3600
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    with pytest.raises(OSError):
        b.close("BTC", 100_000.0, end + 1, "manual")
    assert b.broker.positions["BTC"].qty == qty and b.pending["BTC"].kind == "close"


@pytest.mark.parametrize("before", [1, 3600])
def test_close_now_refuses_a_time_before_the_position_opened_and_keeps_the_waiting_close(before):
    store = FakeStore()
    b = mk_book(store=store)
    pos = open_long(b)
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    writes = list(store.writes)
    with pytest.raises(ValueError, match="before the BTC position opened"):
        b.close("BTC", 100_000.0, pos.opened_at - before, "end_of_data")
    assert b.broker.positions["BTC"] == pos and b.pending["BTC"].kind == "close"
    assert store.writes == writes
    (trade,) = b.close("BTC", 100_000.0, pos.opened_at, "end_of_data")        # the open's own second is fine
    assert trade.closed_at == pos.opened_at and b.pending == {}


def test_a_close_now_is_not_followed_after_the_exit():
    store = FakeStore()
    b = mk_book(store=store)
    open_long(b)
    (trade,) = b.close("BTC", 100_000.0, NOW + 120, "risk_off", meta={"gap_unreplayable": True})
    b.on_bar_1m("BTC", mk_bar(NOW + 120, 100_000, 101_000, 99_900, 100_900), XIN)
    assert "post_exit_mfe_r" not in trade.meta and store.meta == []


# ------------------------------------------------------------------------------------------------ expiry, drop, note

def test_a_market_entry_expires_after_exactly_60_seconds():
    b = mk_book()
    b.consider(mk_setup(), mk_snap(), NOW)
    assert b.expire_pending(NOW + 59.999) == []
    (d,) = b.expire_pending(NOW + 60)
    assert (d.action, d.code, d.trigger_id) == ("skip", "expired", mk_setup().trigger_id)
    assert b.pending == {}


def test_drop_pending_journals_entries_and_drops_closes_quietly():
    store = FakeStore()
    b = mk_book(store=store)
    pos = open_long(b)
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    b.consider(eth, mk_snap("ETH", 3_000.0), NOW)
    before = len(store.decisions)
    (d,) = b.drop_pending(NOW + 5)
    assert (d.symbol, d.code, d.reason) == ("ETH", "shutdown", "the desk stopped before the order filled")
    assert b.pending == {}
    assert "BTC" in b.broker.positions                  # positions stay open
    assert len(store.decisions) == before + 1


def test_note_skip_journals_without_using_the_id():
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup()
    d = b.note_skip("BTC", NOW, "replayed", "decision bar too old: no entries", setup)
    assert (d.code, d.reason, d.side, d.kind, d.score, d.trigger_id) == (
        "replayed", "decision bar too old: no entries", "long", "breakout", 70.0, setup.trigger_id)
    assert store.decisions == [d]
    assert not b.used(setup.trigger_id, NOW)
    bare = b.note_skip("ETH", NOW, "replayed", "decision bar too old: no entries")
    assert bare.side is None and bare.trigger_id == ""


def test_note_skip_refuses_an_unknown_code():
    with pytest.raises(ValueError):
        mk_book().note_skip("BTC", NOW, "whatever", "nope")


def test_cancel_entries_journals_each_waiting_entry_and_keeps_the_waiting_closes():
    store = FakeStore()
    b = mk_book("retest", store=store)
    pos = open_long(b, mk_setup(kind="pullback"))         # a pullback enters at market in the retest book
    end = pos.opened_at + 4 * 3600
    b.on_bar_1m("BTC", time_bar(pos), XIN)                # a close waits for BTC from `end`
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0, ts=end)
    sol = mk_setup("SOL", side="short", kind="pullback", price=150.0, stop_d=1.5, target_d=4.5, atr=0.6,
                   level_d=0.3, ts=end)
    assert b.consider(eth, mk_snap("ETH", 3_000.0, ts=end), end) is None     # a retest limit at 2,994
    assert b.consider(sol, mk_snap("SOL", 150.0, ts=end), end) is None       # a market entry
    assert b.fill_pending("ETH", 2_999.0, end + 30).opened == []             # not through the limit
    before = len(store.decisions)
    got = b.cancel_entries(end + 40)
    assert [(d.symbol, d.action, d.code, d.reason, d.ts) for d in got] == [
        ("ETH", "skip", "event", "event window opened: entry cancelled", end + 40),
        ("SOL", "skip", "event", "event window opened: entry cancelled", end + 40)]
    assert (got[0].trigger_id, got[0].side, got[0].kind, got[0].score) == (eth.trigger_id, "long", "breakout", 70.0)
    assert store.decisions[before:] == got
    assert set(b.pending) == {"BTC"} and b.pending["BTC"].kind == "close"
    assert b.cancel_entries(end + 41) == []
    kept = store.kv["trigger_ids:retest"]                 # the event frees both ids; the BTC trade's stays
    assert eth.trigger_id not in kept and sol.trigger_id not in kept
    assert kept[mk_setup(kind="pullback").trigger_id]["outcome"] == "enter"


def test_an_event_cancel_frees_the_id_so_the_level_can_trade_after_the_window():
    """`event` is a safety code: nothing was decided on the setup's merits, so, like a safety skip at the
    decision, the cancel journals the entry and leaves the level free."""
    store = FakeStore()
    b = mk_book(store=store)
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    assert b.consider(eth, mk_snap("ETH", 3_000.0), NOW) is None
    (d,) = b.cancel_entries(NOW + 30)
    assert (d.code, d.trigger_id) == ("event", eth.trigger_id) and b.pending == {}
    assert store.decisions == [d] and not b.used(eth.trigger_id, NOW + 30)
    assert store.kv["trigger_ids:base"] == {}
    assert b.consider(eth, mk_snap("ETH", 3_000.0), NOW + 300) is None      # the window is over: queued again


@pytest.mark.parametrize("code", sorted(SAFETY_BLOCKERS))
def test_every_safety_code_frees_the_id_on_a_cancel(code):
    b = mk_book()
    assert b.consider(mk_setup(), mk_snap(), NOW) is None
    (d,) = b.cancel_entries(NOW + 1, code=code, reason="blocked")
    assert d.code == code and not b.used(mk_setup().trigger_id, NOW + 1)


def test_a_cancel_with_another_code_keeps_the_id_used_and_names_the_cancel():
    store = FakeStore()
    b = mk_book(store=store)
    assert b.consider(mk_setup(), mk_snap(), NOW) is None
    (d,) = b.cancel_entries(NOW + 30, code="shutdown", reason="the desk was paused")
    assert d.code == "shutdown" and b.used(mk_setup().trigger_id, NOW + 30)
    assert store.kv["trigger_ids:base"][mk_setup().trigger_id] == {"ts": NOW, "outcome": "shutdown", "at": NOW + 30}
    again = b.consider(mk_setup(), mk_snap(), NOW + 300)
    assert (again.code, again.reason) == ("used", "already skipped this level at 16:15 (shutdown)")


def test_an_event_cancel_never_frees_a_row_a_later_decision_wrote():
    """Only the row the cancelled order wrote is freed: if the id's row was replaced since (a rearm and a
    new decision), the cancel leaves it alone."""
    store = FakeStore()
    b = mk_book(store=store)
    assert b.consider(mk_setup(), mk_snap(), NOW) is None
    b._used[mk_setup().trigger_id] = (NOW + 5, "score", NOW + 5)            # a newer row for the same id
    b.cancel_entries(NOW + 10)
    assert b.pending == {} and b._used[mk_setup().trigger_id] == (NOW + 5, "score", NOW + 5)


def test_cancel_entries_takes_another_code_and_sentence_and_refuses_unknown_codes():
    b = mk_book()
    b.consider(mk_setup(), mk_snap(), NOW)
    with pytest.raises(ValueError):
        b.cancel_entries(NOW + 1, code="whatever")
    with pytest.raises(ValueError):
        b.cancel_entries(float("nan"))
    assert "BTC" in b.pending
    (d,) = b.cancel_entries(NOW + 1, code="shutdown", reason="the desk was paused")
    assert (d.code, d.reason) == ("shutdown", "the desk was paused") and b.pending == {}


def test_a_cancelled_retest_leaves_no_retest_low_behind():
    b = mk_book("retest")
    assert b.consider(mk_setup(level_d=600.0, stop_d=1_000.0), mk_snap(), NOW) is None    # a limit at 99,400
    assert b.fill_pending("BTC", 99_500.0, NOW + 5).opened == []                       # its retest low: 99,500
    b.cancel_entries(NOW + 10)
    fresh = mk_setup(price=100_050.0, level_d=50.0, stop_d=600.0)                       # a limit at 100,000
    assert b.consider(fresh, mk_snap(price=100_050.0), NOW + 300) is None
    (pos,) = b.fill_pending("BTC", 99_990.0, NOW + 305).opened
    # its own retest low (99,990 - 100) is tighter than the setup's 99,450, which stands; the cancelled
    # order's 99,500 would have pulled the stop out to 99,400
    assert pos.entry == 100_000.0 and pos.stop == pytest.approx(99_450.0)


# ------------------------------------------------------------------------------------------------ decide_all

def spy(book):
    calls = []
    real = book.consider

    def consider(setup, snap, now):
        calls.append(setup.trigger_id)
        return real(setup, snap, now)

    book.consider = consider
    return calls


def ranked_setups():
    def st(tid, symbol="BTC", side="long", kind="breakout", score=70.0, room=3.0):
        return Setup(symbol=symbol, side=side, ts=NOW, kind=kind, trigger_id=tid, score=score,
                     room_r={"15m": room})
    return [st("A", score=80.0), st("I", "ETH", room=math.inf), st("B", "ETH", room=5.0), st("C"),
            st("F", kind="pullback"), st("E", side="short"), st("D", "SOL"), st("G", room=None),
            st("H", score=None)]


SNAPS = {s: mk_snap(s, p) for s, p in (("BTC", 100_000.0), ("ETH", 3_000.0), ("SOL", 150.0))}


@pytest.mark.parametrize("order", [None, "reverse", "shuffle"])
def test_decide_all_ranks_by_score_room_symbol_side_kind_whatever_the_input_order(order):
    setups = ranked_setups()
    if order == "reverse":
        setups = setups[::-1]
    elif order == "shuffle":
        setups = [setups[i] for i in (4, 8, 0, 6, 2, 7, 1, 5, 3)]
    books = [mk_book(), mk_book("score70")]
    calls = [spy(b) for b in books]
    decide_all(books, setups, SNAPS, NOW, ["BTC", "ETH", "SOL"])
    for got in calls:
        assert got == ["A", "I", "B", "C", "F", "E", "D", "G", "H"]


def test_decide_all_uses_the_room_of_each_books_own_basis():
    one = Setup(symbol="BTC", side="long", ts=NOW, kind="breakout", trigger_id="one", score=70.0,
                room_r={"15m": 3.0, "5m": 9.0})
    two = Setup(symbol="BTC", side="long", ts=NOW, kind="breakout", trigger_id="two", score=70.0,
                room_r={"15m": 5.0, "5m": 2.0})
    base, five = mk_book(), mk_book("stop5m")
    calls_base, calls_five = spy(base), spy(five)
    decide_all([base, five], [one, two], SNAPS, NOW, ["BTC"])
    assert calls_base == ["two", "one"] and calls_five == ["one", "two"]


def test_decide_all_gives_the_slot_to_the_best_setup():
    b = mk_book(risk={"max_open_positions": 1})
    btc = mk_setup(score=80.0)
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    out = decide_all([b], [eth, btc], SNAPS, NOW, ["BTC", "ETH"])
    assert [d.code for d in out] == ["max_open"] and out[0].symbol == "ETH"
    assert b.pending["BTC"].kind == "entry"


def test_decide_all_journals_a_setup_without_a_snapshot_and_keeps_its_id():
    b = mk_book()
    setup = mk_setup()
    (d,) = decide_all([b], [setup], {}, NOW, ["BTC"])
    assert d.code == "price_unknown" and d.trigger_id == setup.trigger_id
    assert not b.used(setup.trigger_id, NOW)


# ------------------------------------------------------------------------------------------------ open_books

def books_with(open_books, *names):
    """The named books of a desk whose perps.open_books is `open_books`."""
    pcfg = perps_section_config({"open_books": open_books})
    return [Book(variant_config(pcfg, name), pcfg, store=FakeStore(), clock=lambda: 0.0) for name in names]


def test_every_book_opens_trades_unless_open_books_names_others():
    assert [b.opens for b in books_with(None, "base", "ride")] == [True, True]
    assert [b.opens for b in books_with(["ride"], "base", "ride")] == [False, True]
    assert [b.opens for b in books_with([], "base", "ride")] == [False, False]


def test_a_book_left_out_of_open_books_decides_nothing_and_the_others_trade_as_before():
    off, on = books_with(["ride"], "base", "ride")
    setup = mk_setup()
    out = decide_all([off, on], [setup], SNAPS, NOW, ["BTC"])
    assert out == [] and off.pending == {} and off._store.decisions == []
    assert not off.used(setup.trigger_id, NOW)                  # nothing was decided, so the level stays free
    assert on.pending["BTC"].setup is setup
    assert decide_all([off], [setup], {}, NOW, ["BTC"]) == []       # not even a setup without a price


def test_a_book_left_out_of_open_books_still_manages_the_trade_it_holds():
    off, on = books_with(["ride"], "base", "ride")
    for book in (off, on):                                       # both held the trade when the setting changed
        open_long(book)
    stop = off.broker.positions["BTC"].stop
    low = mk_bar(NOW + 60, 99_900.0, 99_950.0, stop - 50.0, stop - 20.0)
    for book in (off, on):
        assert [t.reason for t in book.on_bar_1m("BTC", low, XIN)] == ["stop_initial"]
        assert book.broker.positions == {}


# ------------------------------------------------------------------------------------------------ a book that follows another

FOLLOW = perps_section_config({"guides": {"base": "loose"}})


def mk_follow(name):
    return Book(variant_config(FOLLOW, name), FOLLOW, store=FakeStore(), clock=lambda: 0.0)


def mk_pair():
    """base follows loose, linked as the engine and the backtester link their books."""
    base, loose = mk_follow("base"), mk_follow("loose")
    book_module.link_guides([base, loose], FOLLOW)
    return base, loose


def test_a_book_that_follows_another_skips_a_coin_the_other_does_not_hold():
    base, _ = mk_pair()
    d = base.consider(mk_setup(), mk_snap(), NOW)
    assert (d.action, d.code) == ("skip", "guide")
    assert d.reason == "the loose book holds no BTC trade"
    assert base.used(mk_setup().trigger_id, NOW + 1)              # used up, like any other filter's skip


def test_a_book_that_follows_another_skips_the_side_the_other_is_not_on():
    base, loose = mk_pair()
    open_long(loose)
    d = base.consider(mk_setup(side="short"), mk_snap(), NOW + 60)
    assert (d.action, d.code) == ("skip", "guide")
    assert d.reason == "the loose book is long BTC, not short"


def test_a_book_that_follows_another_takes_the_side_the_other_holds():
    base, loose = mk_pair()
    open_long(loose)
    assert base.consider(mk_setup(), mk_snap(), NOW + 60) is None               # queued
    assert "BTC" in base.pending


def test_a_books_own_filter_speaks_before_the_book_it_follows():
    base, _ = mk_pair()
    assert base.consider(mk_setup(score=50.0), mk_snap(), NOW).code == "score"


def test_the_followed_book_trades_as_before():
    _, loose = mk_pair()
    assert loose.consider(mk_setup(), mk_snap(), NOW) is None


def test_a_book_whose_guide_was_never_linked_takes_nothing():
    d = mk_follow("base").consider(mk_setup(), mk_snap(), NOW)
    assert (d.action, d.code) == ("skip", "guide")
    assert d.reason == "the loose book is not running"


def test_link_guides_refuses_a_guide_that_does_not_run():
    with pytest.raises(ValueError, match="base follows loose, which is not among the books that run"):
        book_module.link_guides([mk_follow("base")], FOLLOW)


def test_link_guides_leaves_books_that_follow_none_alone():
    b = mk_book()
    book_module.link_guides([b], PCFG)
    assert b.consider(mk_setup(), mk_snap(), NOW) is None


def test_the_guide_skip_has_its_plain_words():
    from ctmc.perps.explain import CODE_MEANINGS
    from ctmc.perps.models import SKIP_CODES
    assert "guide" in SKIP_CODES
    assert CODE_MEANINGS["guide"] == "the book this one follows held no trade on that side of the coin"


# ------------------------------------------------------------------------------------------------ bars and exits

def test_exit_stop_moves_go_through_the_broker():
    b = mk_book()
    pos = open_long(b)
    xin = ExitInputs(atr={"15m": ATR, "1h": 800.0}, trend_1h=-1)
    assert b.on_bar_1m("BTC", flat_bar(NOW + 60), xin) == []
    moved = b.broker.positions["BTC"]
    assert moved.stop == pytest.approx(100_100.0 - max(ATR, 0.75 * pos.r_dist))
    assert moved.flipped is True and moved.stop_reason == "trend_flip"
    assert b.pending == {}


def test_an_open_bar_is_ignored():
    b = mk_book()
    open_long(b)
    assert b.on_bar_1m("BTC", mk_bar(NOW + 60, 100_000, 100_000, 99_000, 99_100, closed=False), XIN) == []
    assert "BTC" in b.broker.positions


def test_a_replayed_bar_runs_no_exits():
    b = mk_book()
    open_long(b)
    b.on_bar_1m("BTC", flat_bar(NOW + 60), XIN)
    stop = b.broker.positions["BTC"].stop
    flip = ExitInputs(atr={"15m": ATR, "1h": 800.0}, trend_1h=-1)
    assert b.on_bar_1m("BTC", flat_bar(NOW + 60), flip) == []         # the same minute again
    assert b.broker.positions["BTC"].stop == stop and not b.broker.positions["BTC"].flipped
    b.on_bar_1m("BTC", flat_bar(NOW + 120), flip)
    assert b.broker.positions["BTC"].flipped


def test_a_bar_the_broker_cannot_trust_runs_no_exits():
    # 6.10: a bar that cannot be trusted is ignored with no store write, so its close moves no stop either
    store = FakeStore()
    b = mk_book(store=store)
    open_long(b)                                          # stop 99,400
    b.on_bar_1m("BTC", flat_bar(NOW), XIN)                # a price the broker trusts: 100,100
    writes = len(store.writes)
    flip = ExitInputs(atr={"15m": ATR, "1h": 800.0}, trend_1h=-1)
    bad = mk_bar(NOW + 60, 100_100, 100_050, 100_000, 100_100)          # the high is below the body
    assert b.on_bar_1m("BTC", bad, flip) == []
    held = b.broker.positions["BTC"]
    assert (held.stop, held.flipped, held.checked_t) == (99_400.0, False, NOW)
    assert len(store.writes) == writes and b.pending == {}
    b.on_bar_1m("BTC", flat_bar(NOW + 120), flip)         # the next bar it trusts does act
    assert b.broker.positions["BTC"].flipped
    assert b.broker.positions["BTC"].stop == pytest.approx(100_100.0 - max(ATR, 0.75 * 620.0))


def test_stop_comes_before_liquidation_when_a_bar_crosses_both():
    b = mk_book()
    pos = open_long(b)
    assert pos.liq_price < pos.stop
    (trade,) = b.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_050, pos.liq_price - 100.0, 95_000), XIN)
    assert trade.reason == "stop_initial"
    assert trade.exit == pytest.approx(pos.stop - 0.3 * (pos.stop - (pos.liq_price - 100.0)))
    assert trade.exit > pos.liq_price
    assert trade.closed_at == NOW + 60


def test_a_bar_that_opens_through_the_liquidation_price_is_a_liquidation():
    b = mk_book()
    pos = open_long(b)
    (trade,) = b.on_bar_1m("BTC", mk_bar(NOW + 60, pos.liq_price - 50.0, pos.liq_price, 90_000,
                                         90_500), XIN)
    assert trade.reason == "liquidation"


def test_a_late_bar_is_checked_without_exits():
    b = mk_book()
    pos = open_long(b)
    b.on_bar_1m("BTC", flat_bar(pos.opened_at + 4 * 3600 + 60), XIN)
    b.drop_pending(pos.opened_at + 4 * 3600 + 120)
    late = mk_bar(NOW + 120, 100_000, 100_010, 99_390, 99_500)
    (trade,) = b.on_late_bar("BTC", late, pos.opened_at + 4 * 3600 + 130)
    assert trade.reason == "stop_initial" and trade.meta.get("late_gap") is True
    assert b.pending == {}


def test_a_late_bar_past_the_hold_limit_queues_no_close():
    b = mk_book()
    pos = open_long(b)
    assert b.on_late_bar("BTC", flat_bar(NOW + 60), pos.opened_at + 5 * 3600) == []
    assert b.pending == {} and "BTC" in b.broker.positions


def test_a_tick_through_the_stop_closes():
    b = mk_book()
    pos = open_long(b)
    (trade,) = b.on_tick("BTC", 99_300.0, 100_000.0, NOW + 30)
    assert trade.reason == "stop_initial" and trade.closed_at == NOW + 30


def test_funding_settles_through_the_broker_once():
    b = mk_book()
    pos = open_long(b)
    margin = pos.margin
    assert b.settle_funding("BTC", 0.0001, 8.0, 100_000.0, NOW + 3600) == []
    paid = pos.qty * 100_000.0 * 0.0001
    assert b.broker.positions["BTC"].margin == pytest.approx(margin - paid)
    assert b.settle_funding("BTC", 0.0001, 8.0, 100_000.0, NOW + 3600) == []      # a replay pays nothing
    assert b.broker.positions["BTC"].margin == pytest.approx(margin - paid)


def test_funding_that_uses_up_the_margin_is_a_liquidation():
    b = mk_book()
    open_long(b)
    (trade,) = b.settle_funding("BTC", 1.0, 8.0, 100_000.0, NOW + 3600)
    assert trade.reason == "liquidation" and b.broker.positions == {}


@pytest.mark.parametrize("name,at,expect", [
    ("scale", "level", lambda pos: 102_000.0),
    ("base", 1.5, lambda pos: pos.entry + 1.5 * pos.r_dist),
])
def test_partials_follow_partial_at(name, at, expect):
    b = mk_book(name, exits={"partial_at": at, "partial_pct": 0.4})
    pos = open_long(b)
    assert pos.partial_px == pytest.approx(expect(pos)) and pos.partial_pct == 0.4


def test_a_level_partial_with_open_sky_uses_the_fallback_r():
    b = mk_book("scale")
    pos = open_long(b, mk_setup(target_d=None))
    assert pos.partial_px == pytest.approx(pos.entry + 2.0 * pos.r_dist)
    assert pos.partial_pct == 0.5


def test_no_partial_without_partial_at():
    pos = open_long(mk_book())
    assert pos.partial_px is None and pos.partial_pct == 0.0


def test_a_stop_out_is_followed_for_post_exit_h_and_its_best_move_is_stored():
    store = FakeStore()
    b = mk_book(store=store)
    pos = open_long(b)
    (trade,) = b.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_010, 99_390, 99_500), XIN)
    assert trade.exit == pytest.approx(99_400.0 * (1 - STOP_SLIP))
    b.on_bar_1m("BTC", mk_bar(NOW + 60, 99_500, 99_800, 99_400, 99_700), XIN)
    assert trade.meta["post_exit_mfe_r"] == pytest.approx((99_800.0 - trade.exit) / pos.r_dist)
    b.on_bar_1m("BTC", mk_bar(NOW + 120, 99_700, 100_500, 99_600, 100_400), XIN)
    b.on_bar_1m("BTC", mk_bar(NOW + 180, 100_400, 100_450, 100_000, 100_100), XIN)   # no better
    last = NOW + 60 + 4 * 3600 - 60                                                  # ends at the window
    b.on_bar_1m("BTC", mk_bar(last, 100_000, 100_700, 99_900, 100_000), XIN)
    b.on_bar_1m("BTC", mk_bar(last + 60, 100_000, 110_000, 99_900, 100_000), XIN)    # after the window
    best = (100_700.0 - trade.exit) / pos.r_dist
    assert trade.meta["post_exit_mfe_r"] == pytest.approx(best)
    assert [m[2]["post_exit_mfe_r"] for m in store.meta] == pytest.approx(
        [(99_800.0 - trade.exit) / pos.r_dist, (100_500.0 - trade.exit) / pos.r_dist, best])
    assert all(m[:2] == (trade.id, trade.piece) for m in store.meta)


def test_a_stop_out_that_never_recovers_stores_zero():
    store = FakeStore()
    b = mk_book(store=store)
    open_long(b)
    (trade,) = b.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_010, 99_340, 99_350), XIN)
    b.on_bar_1m("BTC", mk_bar(NOW + 60, 99_000, 99_100, 98_000, 98_100), XIN)
    assert trade.meta["post_exit_mfe_r"] == 0.0


def test_no_post_exit_tracking_when_post_exit_h_is_zero():
    pcfg = copy.deepcopy(PCFG)
    pcfg["post_exit_h"] = 0
    store = FakeStore()
    b = Book(vcfg(), pcfg, store=store, clock=lambda: 0.0)
    open_long(b)
    (trade,) = b.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_010, 99_390, 99_500), XIN)
    b.on_bar_1m("BTC", mk_bar(NOW + 60, 99_500, 101_000, 99_400, 100_900), XIN)
    assert "post_exit_mfe_r" not in trade.meta and store.meta == []


def test_a_time_close_is_not_followed_after_the_exit():
    store = FakeStore()
    b = mk_book(store=store)
    pos = open_long(b)
    b.on_bar_1m("BTC", time_bar(pos), XIN)
    (trade,) = b.fill_pending("BTC", 100_200.0, pos.opened_at + 4 * 3600 + 1).closed
    b.on_bar_1m("BTC", mk_bar(pos.opened_at + 4 * 3600, 100_200, 101_000, 100_100, 100_900), XIN)
    assert "post_exit_mfe_r" not in trade.meta and store.meta == []


# ------------------------------------------------------------------------------------------------ trigger ids

def test_an_id_rearms_at_exactly_trigger_ttl_h():
    b = mk_book()
    setup = mk_setup()
    b.consider(setup, mk_snap(), NOW)
    assert b.used(setup.trigger_id, NOW + 4 * 3600 - 1)
    assert not b.used(setup.trigger_id, NOW + 4 * 3600)
    assert not b.used("BTC:long:breakout:12345.0", NOW)


@pytest.mark.parametrize("side,close,rearmed", [
    ("long", 99_800.0 - 0.5 * ATR - 1.0, True),
    ("long", 99_800.0 - 0.5 * ATR, False),            # back past the level by exactly half an ATR: not yet
    ("short", 100_200.0 + 0.5 * ATR + 1.0, True),
    ("short", 100_200.0 + 0.5 * ATR, False),
])
def test_rearm_needs_a_15m_close_back_past_the_level_by_half_an_atr(side, close, rearmed):
    store = FakeStore()
    b = mk_book(store=store)
    setup = mk_setup(side=side)
    b.consider(setup, mk_snap(), NOW)
    b.rearm("BTC", close, ATR, NOW + 900)
    assert b.used(setup.trigger_id, NOW + 900) is not rearmed
    assert (setup.trigger_id in store.kv["trigger_ids:base"]) is not rearmed


def test_rearm_leaves_other_symbols_and_unknown_atr_alone():
    b = mk_book()
    setup = mk_setup()
    b.consider(setup, mk_snap(), NOW)
    b.rearm("ETH", 1.0, 0.1, NOW + 900)
    b.rearm("BTC", 90_000.0, None, NOW + 900)
    assert b.used(setup.trigger_id, NOW + 900)


def test_used_ids_are_pruned_after_48_hours():
    store = FakeStore()
    b = mk_book(store=store)
    first = mk_setup()
    b.consider(first, mk_snap(), NOW)
    b.drop_pending(NOW + 1)
    later = NOW + 48 * 3600
    b.consider(mk_setup(kind="pullback", tid="BTC:long:pullback:99500.0"), mk_snap(), later)
    assert set(store.kv["trigger_ids:base"]) == {"BTC:long:pullback:99500.0"}


def test_used_ids_load_from_the_store_at_start_and_bad_rows_are_ignored():
    store = FakeStore({"trigger_ids:base": {
        "BTC:long:breakout:99800.0": NOW,                                     # an old row: the time only
        "BTC:short:breakout:100200.0": {"ts": NOW, "outcome": "score"},
        "ETH:long:breakout:2994.0": {"ts": NOW, "outcome": "whatever"},         # an outcome no code knows
        "bad": "x", "nan": float("nan"), "no_ts": {"outcome": "enter"}, "bad_ts": {"ts": "x", "outcome": "enter"},
        "list": [NOW, "enter"]}})
    b = mk_book(store=store)
    for tid in ("BTC:long:breakout:99800.0", "BTC:short:breakout:100200.0", "ETH:long:breakout:2994.0"):
        assert b.used(tid, NOW + 10)
    for tid in ("bad", "nan", "no_ts", "bad_ts", "list"):
        assert not b.used(tid, NOW + 10)
    assert b.consider(mk_setup(), mk_snap(), NOW + 10).reason == "already decided this level"
    assert b.consider(mk_setup(side="short"), mk_snap(), NOW + 10).reason == \
        "already skipped this level at 16:15 (score)"
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    assert b.consider(eth, mk_snap("ETH", 3_000.0), NOW + 10).reason == "already decided this level"


def test_an_id_stamped_more_than_300_s_ahead_is_corrupt_and_pruned():
    store = FakeStore({"trigger_ids:base": {
        "BTC:long:breakout:99800.0": {"ts": NOW + 301, "outcome": "score"},
        "BTC:short:breakout:100200.0": {"ts": NOW + 300, "outcome": "score"}}})
    b = mk_book(store=store)
    assert not b.used("BTC:long:breakout:99800.0", NOW)
    assert b.used("BTC:short:breakout:100200.0", NOW)          # a few minutes of clock skew is tolerated
    b.rearm("ETH", 3_000.0, 12.0, NOW)                         # a rearm (or a use) prunes the corrupt row
    assert set(store.kv["trigger_ids:base"]) == {"BTC:short:breakout:100200.0"}
    assert b.consider(mk_setup(), mk_snap(), NOW) is None      # and the level trades again
    assert store.kv["trigger_ids:base"]["BTC:long:breakout:99800.0"] == {"ts": NOW, "outcome": "queued", "at": NOW}


def test_a_decision_that_sees_a_corrupt_id_prunes_it_so_it_never_blocks_the_level_later():
    # a safety skip uses nothing, yet the decision has seen rows stamped 400 s ahead of it: they go now, or
    # once the clock passes their stamp they would read as a skip that never happened
    store = FakeStore({"trigger_ids:base": {
        "BTC:long:breakout:99800.0": {"ts": NOW + 400, "outcome": "score"},
        "ETH:long:breakout:2994.0": {"ts": NOW + 400, "outcome": "enter"}}})
    b = mk_book(store=store)
    d = b.consider(mk_setup(blockers={"event": "CPI release in 10 minutes"}), mk_snap(), NOW)
    assert d.code == "event" and store.kv["trigger_ids:base"] == {}
    later = NOW + 900
    assert b.consider(mk_setup(ts=later), mk_snap(ts=later), later) is None
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0, ts=later)
    assert b.consider(eth, mk_snap("ETH", 3_000.0, ts=later), later) is None


# ------------------------------------------------------------------------------------------------ the shadow run

def shadow_books():
    return [mk_book(), mk_book("score80"), Book(vcfg(rename="tight", risk={"max_loss_usd": 1.0}), PCFG,
                                                 store=FakeStore(), clock=lambda: 0.0)]


def open_shadows(shadow):
    """The shadow's open positions (test-only peek at its private state)."""
    return [sh.broker.positions.get(sh.setup.symbol) for sh in shadow._open.values()]


def test_a_shadow_trade_has_leverage_1_and_1000_notional_with_the_stop_widened_from_the_fill():
    sb = ShadowBook(PCFG, shadow_books(), store=FakeStore())
    sb.consider(mk_setup(stop_d=300.0), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    (pos,) = open_shadows(sb)
    fill = 100_000.0 * (1 + SLIP)
    assert pos.entry == pytest.approx(fill) and pos.leverage == 1.0
    assert pos.margin == pytest.approx(1_000.0) and pos.qty == pytest.approx(1_000.0 / fill)
    assert fill - pos.stop == pytest.approx(0.005406 * fill, abs=1e-6)


def test_a_shadow_stop_out_records_its_outcome_with_every_books_verdict():
    store = FakeStore()
    sb = ShadowBook(PCFG, shadow_books(), store=store)
    setup = mk_setup(blockers={"bias": "the higher timeframes lean the other way"})
    sb.consider(setup, mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    (o,) = sb.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_010, 99_390, 99_500), XIN)
    assert store.shadows == [o]
    assert (o.trigger_id, o.symbol, o.side, o.kind, o.ts, o.score) == (
        setup.trigger_id, "BTC", "long", "breakout", NOW, 70.0)
    assert o.reason == "stop_initial" and o.net_r == pytest.approx(-1.0, abs=1e-9)
    assert o.verdicts == {"base": "bias", "score80": "bias", "tight": "bias"}
    assert o.blockers == ["bias"] and o.components == setup.components
    assert o.features["target_kind"] == "level"


def test_shadow_verdicts_and_the_books_digest():
    store = FakeStore()
    sb = ShadowBook(PCFG, shadow_books(), store=store)
    sb.consider(mk_setup(), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    (o,) = sb.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_010, 99_390, 99_500), XIN)
    assert o.verdicts == {"base": "", "score80": "score", "tight": "loss_cap"}
    books = o.features["books"]
    assert set(books) == {"base", "score80"}                # every book whose plan passed
    base = books["base"]
    assert set(base) == {"cost_r", "leverage", "cap", "stop_pct"}
    assert base["leverage"] == 10.0 and base["cap"] == 15.0 and base["cost_r"] > 0
    assert base["stop_pct"] == pytest.approx(620.0 / 100_020.0)


def test_one_shadow_per_trigger_id_until_trigger_ttl_h():
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    setup = mk_setup()
    sb.consider(setup, mk_snap(), NOW)
    sb.consider(setup, mk_snap(), NOW + 30)
    sb.fill_pending("BTC", 100_000.0, NOW + 31)
    assert len(open_shadows(sb)) == 1
    later = NOW + 4 * 3600
    sb.consider(mk_setup(ts=later), mk_snap(ts=later), later)
    sb.fill_pending("BTC", 100_000.0, later + 1)
    assert len(open_shadows(sb)) == 2


def test_a_setup_without_a_default_basis_stop_is_not_shadowed():
    sb = ShadowBook(PCFG, [mk_book()], store=FakeStore())
    sb.consider(mk_setup(stops={"5m": 99_700.0}), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW + 1)
    assert open_shadows(sb) == []


def test_a_shadow_time_exit_fills_at_the_next_price_and_that_fill_returns_it():
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    sb.consider(mk_setup(), mk_snap(), NOW)
    assert sb.fill_pending("BTC", 100_000.0, NOW) == []          # an entry finishes nothing
    t = NOW + 4 * 3600 - 60
    assert sb.on_bar_1m("BTC", flat_bar(t), XIN) == []
    (o,) = sb.fill_pending("BTC", 100_200.0, t + 61)
    assert store.shadows == [o] and o.reason == "time"
    assert o.exit == pytest.approx(100_200.0 * (1 - SLIP))
    assert sb.on_bar_1m("BTC", flat_bar(t + 60), XIN) == []     # returned once, by the call that finished it
    assert sb.on_bar_1m("BTC", flat_bar(t + 120), XIN) == []


def test_a_shadow_close_inside_an_event_window_pays_the_event_slippage_like_the_book():
    mult = COSTS["event_slip_mult"]
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    sb.consider(mk_setup(), mk_snap(), NOW)
    assert sb.fill_pending("BTC", 100_000.0, NOW, in_event=True) == []        # an entry ignores in_event
    (pos,) = open_shadows(sb)
    assert pos.entry == pytest.approx(100_000.0 * (1 + SLIP))
    t = NOW + 4 * 3600 - 60
    assert sb.on_bar_1m("BTC", flat_bar(t), XIN) == []
    (o,) = sb.fill_pending("BTC", 100_200.0, t + 61, None, 0.0004, in_event=True)
    assert o.exit == pytest.approx(100_200.0 * (1 - SLIP * mult - 0.0002))     # half the spread is not scaled


def test_a_shadow_close_at_the_next_bar_open_takes_in_event_too():
    mult = COSTS["event_slip_mult"]
    sb = ShadowBook(PCFG, [mk_book()], store=FakeStore())
    sb.consider(mk_setup(), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    t = NOW + 4 * 3600 - 60
    assert sb.on_bar_1m("BTC", flat_bar(t), XIN) == []
    (o,) = sb.on_bar_1m("BTC", flat_bar(t + 60, 100_300.0), XIN, in_event=True)
    assert o.exit == pytest.approx(100_300.0 * (1 - SLIP * mult))


def test_shadow_fill_pending_takes_in_event_only_by_keyword():
    sb = ShadowBook(PCFG, [mk_book()], store=FakeStore())
    with pytest.raises(TypeError):
        sb.fill_pending("BTC", 100_000.0, NOW, None, None, True)


def test_a_shadow_close_fills_at_the_next_bar_open_when_no_trade_was_passed():
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    sb.consider(mk_setup(), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    t = NOW + 4 * 3600 - 60
    assert sb.on_bar_1m("BTC", flat_bar(t), XIN) == []          # the time exit asks for a close at t + 60
    sb.fill_pending("BTC", 100_200.0, t + 30)                   # a price from before the ask fills nothing
    assert store.shadows == []
    (o,) = sb.on_bar_1m("BTC", flat_bar(t + 60, 100_300.0), XIN)
    assert o.reason == "time" and o.closed_at == t + 60
    assert o.exit == pytest.approx(100_300.0 * (1 - SLIP)) and store.shadows == [o]
    assert sb.on_bar_1m("BTC", flat_bar(t + 120), XIN) == []


def test_a_shadow_outcome_without_a_usable_setup_time_uses_the_decision_time():
    sb = ShadowBook(PCFG, [mk_book()], store=FakeStore())
    setup = mk_setup()
    setup.ts = float("nan")
    sb.consider(setup, mk_snap(), NOW + 5)
    (o,) = sb.on_bar_1m("BTC", mk_bar(NOW + 60, 100_000, 100_010, 99_390, 99_500), XIN)
    assert o.ts == NOW + 5


def test_a_shadow_late_bar_through_the_stop_closes_it():
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    sb.consider(mk_setup(), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    sb.on_bar_1m("BTC", flat_bar(NOW + 60), XIN)
    (o,) = sb.on_late_bar("BTC", mk_bar(NOW, 100_000, 100_010, 99_000, 99_100), NOW + 200)
    assert o.reason == "stop_initial" and store.shadows == [o]


def test_shadow_funding_is_settled_and_can_liquidate():
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    sb.consider(mk_setup(), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    assert sb.settle_funding("BTC", 0.0001, 8.0, 100_000.0, NOW + 3600) == []
    (pos,) = open_shadows(sb)
    assert pos.funding_paid == pytest.approx(pos.qty * 100_000.0 * 0.0001)
    (o,) = sb.settle_funding("BTC", 2.0, 8.0, 100_000.0, NOW + 7200)
    assert o.reason == "liquidation" and store.shadows == [o]
    assert sb.on_bar_1m("BTC", flat_bar(NOW + 7200), XIN) == []


def test_open_shadows_are_never_recorded():
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    sb.consider(mk_setup(), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    sb.on_bar_1m("BTC", flat_bar(NOW), XIN)
    assert store.shadows == []


def test_a_full_shadow_run_leaves_the_new_setup_out_and_follows_the_open_ones_to_their_end(monkeypatch):
    # Dropping the oldest open shadow to make room would lose every long runner unrecorded: the record
    # would keep the quick stop-outs only and make every skipped setup look like a loser.
    monkeypatch.setattr(book_module, "_SHADOW_MAX", 2)
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    for i in range(3):                                           # three levels, a second apart
        sb.consider(mk_setup(tid=f"BTC:long:breakout:{i}"), mk_snap(ts=NOW + i), NOW + i)
        sb.fill_pending("BTC", 100_000.0, NOW + i)
    assert [sh.setup.trigger_id for sh in sb._open.values()] == ["BTC:long:breakout:0", "BTC:long:breakout:1"]
    assert sb.left_out == 1
    outcomes = sb.on_bar_1m("BTC", mk_bar(NOW + 60, 100_000, 100_010, 99_390, 99_500), XIN)   # the next minute
    assert [o.trigger_id for o in outcomes] == ["BTC:long:breakout:0", "BTC:long:breakout:1"]
    assert store.shadows == outcomes and all(o.reason == "stop_initial" for o in outcomes)


def test_a_full_shadow_run_takes_setups_again_once_a_shadow_has_closed(monkeypatch):
    monkeypatch.setattr(book_module, "_SHADOW_MAX", 1)
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    sb.consider(mk_setup(tid="BTC:long:breakout:0"), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    sb.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_010, 99_390, 99_500), XIN)       # stopped out: room again
    later = NOW + 120
    sb.consider(mk_setup(tid="BTC:long:breakout:1", ts=later), mk_snap(ts=later), later)
    sb.fill_pending("BTC", 100_000.0, later)
    assert [sh.setup.trigger_id for sh in sb._open.values()] == ["BTC:long:breakout:1"] and sb.left_out == 0


def test_a_full_shadow_run_says_so_once_and_then_only_every_1000th_time(monkeypatch, caplog):
    # a replayed month met a full run 60,000 times; one log line each buried everything else
    monkeypatch.setattr(book_module, "_SHADOW_MAX", 1)
    sb = ShadowBook(PCFG, [mk_book()], store=FakeStore())
    with caplog.at_level("WARNING", logger=book_module.log.name):
        for i in range(1_002):
            sb.consider(mk_setup(tid=f"BTC:long:breakout:{i}"), mk_snap(ts=NOW + i), NOW + i)
            sb.fill_pending("BTC", 100_000.0, NOW + i)
    said = [r.getMessage() for r in caplog.records if "shadow run" in r.getMessage()]
    assert sb.left_out == 1_001 and len(said) == 2
    assert "1 setup" in said[0] and "1,000 setups" in said[1]


def test_a_pending_shadow_lapses_after_60_seconds_without_a_price():
    sb = ShadowBook(PCFG, [mk_book()], store=FakeStore())
    sb.consider(mk_setup(), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW + 60)
    assert open_shadows(sb) == []


def test_a_pending_shadow_fills_at_the_next_bar_open_when_no_trade_was_passed():
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    sb.consider(mk_setup(), mk_snap(), NOW)
    (o,) = sb.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_010, 99_390, 99_500), XIN)
    assert o.entry == pytest.approx(100_000.0 * (1 + SLIP)) and o.opened_at == NOW
    assert o.reason == "stop_initial"


def test_a_pending_shadow_is_not_filled_by_a_bar_after_a_gap():
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    sb.consider(mk_setup(), mk_snap(), NOW)
    assert sb.on_bar_1m("BTC", flat_bar(NOW + 60, 100_000.0), XIN) == []     # the NOW bar never came
    assert open_shadows(sb) == [] and store.shadows == []


def test_a_shadow_ignores_other_symbols():
    sb = ShadowBook(PCFG, [mk_book()], store=FakeStore())
    sb.consider(mk_setup(), mk_snap(), NOW)
    sb.fill_pending("ETH", 3_000.0, NOW)
    assert sb.on_bar_1m("ETH", flat_bar(NOW, 3_000.0), XIN) == []
    assert open_shadows(sb) == []
    sb.fill_pending("BTC", 100_000.0, NOW + 1)
    assert len(open_shadows(sb)) == 1


def test_a_shadow_ignores_a_bar_the_broker_cannot_trust():
    sb = ShadowBook(PCFG, [mk_book()], store=FakeStore())
    sb.consider(mk_setup(), mk_snap(), NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)                # fill 100,020, stop 99,400 (wider than the floor)
    assert sb.on_bar_1m("BTC", flat_bar(NOW), XIN) == []
    flip = ExitInputs(atr={"15m": ATR, "1h": 800.0}, trend_1h=-1)
    bad = mk_bar(NOW + 60, 100_100, 100_050, 100_000, 100_100)          # the high is below the body
    assert sb.on_bar_1m("BTC", bad, flip) == []
    (pos,) = open_shadows(sb)
    assert (pos.stop, pos.flipped, pos.checked_t) == (99_400.0, False, NOW)
    sb.on_bar_1m("BTC", flat_bar(NOW + 120), flip)
    (pos,) = open_shadows(sb)
    assert pos.flipped


def test_a_shadow_refuses_a_snapshot_for_another_coin_like_the_book():
    # the verdicts would be judged on another coin's price; Book.consider treats this as a caller bug too
    store = FakeStore()
    sb = ShadowBook(PCFG, [mk_book()], store=store)
    with pytest.raises(ValueError):
        sb.consider(mk_setup(), mk_snap("ETH", 3_000.0), NOW)
    with pytest.raises(ValueError):
        sb.consider(mk_setup(), None, NOW)
    sb.fill_pending("BTC", 100_000.0, NOW)
    assert open_shadows(sb) == []
    sb.consider(mk_setup(), mk_snap(), NOW)               # the id was not used up by the refused calls
    sb.fill_pending("BTC", 100_000.0, NOW)
    assert len(open_shadows(sb)) == 1


# ------------------------------------------------------------------------------------------------ malformed numbers

def test_numbers_too_large_for_a_float_are_unknown_not_a_crash():
    # paper, risk and exits read an int no float can hold as unknown; the book must not crash on one either
    huge = 10 ** 400
    store = FakeStore({"trigger_ids:base": {"BTC:long:breakout:99800.0": huge,
                                            "BTC:short:breakout:100200.0": NOW}})
    b = mk_book(store=store)                              # the corrupt saved time is a bad row: ignored
    assert not b.used("BTC:long:breakout:99800.0", NOW + 10)
    assert b.used("BTC:short:breakout:100200.0", NOW + 10)
    assert b.consider(mk_setup(), mk_snap(), NOW) is None
    assert b.fill_pending("BTC", huge, NOW + 1) == FillResult()
    assert b.fill_pending("BTC", 100_000.0, huge) == FillResult()
    assert b.pending["BTC"].kind == "entry"
    b.rearm("BTC", huge, ATR, NOW + 900)
    b.rearm("BTC", 100_000.0, huge, NOW + 900)
    assert b.used("BTC:long:breakout:99800.0", NOW + 10)
    with pytest.raises(ValueError):
        b.expire_pending(huge)
    assert b.on_bar_1m("BTC", mk_bar(60 * huge, 1, 1, 1, 1), XIN) == []
    sb = ShadowBook(PCFG, [mk_book()], store=FakeStore())
    sb.consider(mk_setup(), mk_snap(), NOW)
    assert sb.fill_pending("BTC", huge, NOW) == []
    assert sb.fill_pending("BTC", 100_000.0, huge) == []
    assert sb.on_bar_1m("BTC", mk_bar(60 * huge, 1, 1, 1, 1), XIN) == []
    assert open_shadows(sb) == []
    odd = mk_setup(score=huge, room={"15m": huge}, tid="BTC:long:breakout:99000.0")
    first, second = decide_all([mk_book()], [odd, mk_setup()], {}, NOW, ["BTC"])
    assert (first.trigger_id, second.trigger_id) == (mk_setup().trigger_id, odd.trigger_id)
    assert second.code == "price_unknown" and second.score is None


# ------------------------------------------------------------------------------------------------ real store

def test_decisions_and_post_exit_reach_a_real_store(tmp_path):
    store = PerpsStore(tmp_path / "perps.sqlite")
    try:
        b = Book(vcfg(), PCFG, store=store, clock=lambda: 0.0)
        setup = mk_setup()
        b.consider(setup, mk_snap(), NOW)
        b.fill_pending("BTC", 100_000.0, NOW)
        b.consider(mk_setup(score=40.0, tid="BTC:long:breakout:99000.0"), mk_snap(), NOW)
        (trade,) = b.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_010, 99_390, 99_500), XIN)
        b.on_bar_1m("BTC", mk_bar(NOW + 60, 99_500, 100_100, 99_400, 100_000), XIN)
        got = [(d.action, d.code, d.trigger_id) for d in store.decisions(variant="base")]
        assert got == [("enter", "", setup.trigger_id), ("skip", "score", "BTC:long:breakout:99000.0")]
        assert store.decisions(variant="base")[0].plan.stop == 99_400.0
        (piece,) = [t for t in store.trades(variant="base") if t.piece == 1]
        assert piece.meta["post_exit_mfe_r"] == pytest.approx(trade.meta["post_exit_mfe_r"])

        sb = ShadowBook(PCFG, [b], store=store)
        sb.consider(mk_setup(tid="BTC:long:breakout:99100.0"), mk_snap(), NOW + 900)
        sb.fill_pending("BTC", 100_000.0, NOW + 900)
        (o,) = sb.on_bar_1m("BTC", mk_bar(NOW + 900, 100_000, 100_010, 99_390, 99_500), XIN)
        (stored,) = store.shadow()
        assert stored.trigger_id == o.trigger_id and stored.verdicts == o.verdicts
    finally:
        store.close()


def test_a_restart_keeps_ids_and_positions_and_a_replay_changes_nothing(tmp_path):
    path = tmp_path / "perps.sqlite"
    store = PerpsStore(path)
    b = Book(vcfg(), PCFG, store=store, clock=lambda: 0.0)
    setup = mk_setup()
    b.consider(setup, mk_snap(), NOW)
    b.fill_pending("BTC", 100_000.0, NOW)
    b.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_100, 99_900, 100_050), XIN)
    assert b.settle_funding("BTC", 0.0001, 8.0, 100_050.0, NOW + 120) == []
    before = copy.deepcopy(b.broker.positions["BTC"])
    store.close()

    store = PerpsStore(path)
    try:
        again = Book(vcfg(), PCFG, store=store, clock=lambda: 0.0)
        assert again.used(setup.trigger_id, NOW + 600)
        pos = copy.deepcopy(again.broker.positions["BTC"])
        assert (pos.id, pos.stop, pos.margin, pos.checked_t, pos.funding_ts) == (
            before.id, before.stop, before.margin, before.checked_t, before.funding_ts)
        assert pos.funding_ts == NOW + 120 and pos.checked_t == NOW
        # the same minute replayed, even with a low through the stop, and the same settlement replayed
        assert again.on_bar_1m("BTC", mk_bar(NOW, 100_000, 100_100, 99_000, 99_100), XIN) == []
        assert again.settle_funding("BTC", 0.0001, 8.0, 100_050.0, NOW + 120) == []
        assert again.pending == {}
        assert again.broker.positions["BTC"] == pos
        (stored,) = store.positions("base")
        assert (stored.margin, stored.funding_paid, stored.checked_t) == (pos.margin, pos.funding_paid,
                                                                          pos.checked_t)
        d = again.consider(mk_setup(), mk_snap(), NOW + 600)
        assert (d.code, d.reason) == ("used", "already traded this level at 16:15")
    finally:
        store.close()


def test_a_restart_keeps_what_happened_to_each_id(tmp_path):
    path = tmp_path / "perps.sqlite"
    store = PerpsStore(path)
    b = Book(vcfg(), PCFG, store=store, clock=lambda: 0.0)
    b.consider(mk_setup(score=50.0), mk_snap(), NOW)                          # a filter skip
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    b.consider(eth, mk_snap("ETH", 3_000.0), NOW)                             # queued, then it lapses
    b.expire_pending(NOW + 60)
    sol = mk_setup("SOL", side="short", kind="pullback", price=150.0, stop_d=1.5, target_d=4.5, atr=0.6,
                   level_d=0.3)
    assert b.consider(sol, mk_snap("SOL", 150.0), NOW + 90) is None           # queued when the desk stops
    store.close()
    store = PerpsStore(path)
    try:
        again = Book(vcfg(), PCFG, store=store, clock=lambda: 0.0)
        assert again.consider(mk_setup(), mk_snap(), NOW + 600).reason == "already skipped this level at 16:15 (score)"
        assert again.consider(eth, mk_snap("ETH", 3_000.0), NOW + 600).reason == \
            "already skipped this level at 16:16 (expired)"                  # the time the entry lapsed
        # waiting orders are not restored: the crash row stays "queued" and the level stays used
        assert again.pending == {}
        assert again.consider(sol, mk_snap("SOL", 150.0), NOW + 600).reason == \
            "already queued an entry at this level at 16:16"
    finally:
        store.close()


def test_old_rows_without_an_outcome_time_read_the_use_time():
    store = FakeStore({"trigger_ids:base": {
        "BTC:long:breakout:99800.0": {"ts": NOW, "outcome": "enter"},           # written before "at" existed
        "BTC:short:breakout:100200.0": {"ts": NOW, "outcome": "score", "at": NOW - 600},     # before ts
        "ETH:long:breakout:2994.0": {"ts": NOW, "outcome": "moved", "at": float("nan")},
        "SOL:short:pullback:150.3": {"ts": NOW, "outcome": "queued", "at": "x"}}})
    b = mk_book(store=store)
    assert b.consider(mk_setup(), mk_snap(), NOW + 10).reason == "already traded this level at 16:15"
    assert b.consider(mk_setup(side="short"), mk_snap(), NOW + 10).reason == \
        "already skipped this level at 16:15 (score)"
    eth = mk_setup("ETH", price=3_000.0, stop_d=30.0, target_d=90.0, atr=12.0, level_d=6.0)
    assert b.consider(eth, mk_snap("ETH", 3_000.0), NOW + 10).reason == "already skipped this level at 16:15 (moved)"
