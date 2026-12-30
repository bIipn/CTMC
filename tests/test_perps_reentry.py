"""Going back in after a stop-out (risk.reentry_max): when it is offered, what limits it, where its stop goes."""
from __future__ import annotations

import pytest

import test_perps_book as B
import test_perps_signals as S
from ctmc.perps.book import decide_all
from ctmc.perps.config import perps_section_config
from ctmc.perps.signals import Strategy, passes_variant

RISK = {"reentry_max": 2, "reentry_window_min": 60, "cooldown_after_loss_min": 30,
        "losing_streak_pause": [99, 0], "daily_loss_usd": 1000.0}
LATER = B.NOW + 600


def stopped(book, *, kind="breakout", at=B.NOW, side="long", tid=None):
    """Open a trade at 100,000 and stop it out within the minute; returns the closed trade."""
    s = B.sgn(side)
    setup = B.mk_setup(side=side, kind=kind, tid=tid or f"BTC:{side}:{kind}:{at}")
    assert book.consider(setup, B.mk_snap(), at) is None
    assert len(book.fill_pending("BTC", 100_000.0, at).opened) == 1
    px = 100_000.0 - s * 900
    trades = book.on_tick("BTC", px, px, at + 30)
    assert [t.reason for t in trades] == ["stop_initial"]
    return trades[0]


def offered(book, now=LATER):
    """What the book hands to the strategy: [(side, level, stopped_px, stopped_at)]."""
    asked = []
    book.reentry(B.mk_snap(ts=now), now, lambda *a: asked.append(a))
    return asked


# --- the book: when a re-entry is looked for ------------------------------------------------------------

@pytest.mark.parametrize("side", ["long", "short"])
def test_a_stop_out_offers_the_same_side_again_at_its_entry(side):
    book = B.mk_book(risk=RISK)
    t = stopped(book, side=side)
    assert offered(book) == [(side, t.entry, t.exit, t.closed_at)]


def test_re_entry_is_off_by_default():
    book = B.mk_book()
    stopped(book)
    assert offered(book) == []


def test_the_window_ends():
    book = B.mk_book(risk=RISK)
    t = stopped(book)
    assert offered(book, t.closed_at + 3600) and not offered(book, t.closed_at + 3601)


def test_a_winner_or_a_time_exit_offers_nothing():
    book = B.mk_book(risk=RISK)
    B.open_long(book)
    book.close("BTC", 99_000.0, B.NOW + 60, "manual")
    assert offered(book) == []


def test_re_entries_in_a_row_are_limited_and_a_fresh_trade_starts_over():
    book = B.mk_book(risk=RISK)
    stopped(book)
    stopped(book, kind="reentry", at=B.NOW + 60)
    assert offered(book)
    stopped(book, kind="reentry", at=B.NOW + 120)
    assert offered(book) == []
    book.gate._cooldown_s = 0.0
    stopped(book, at=B.NOW + 240)
    assert offered(book)


def test_nothing_is_offered_while_a_trade_or_an_order_is_there():
    book = B.mk_book(risk={**RISK, "cooldown_after_loss_min": 0})
    stopped(book)
    assert book.consider(B.mk_setup(tid="BTC:long:breakout:9"), B.mk_snap(), LATER) is None
    assert offered(book) == []
    book.fill_pending("BTC", 100_000.0, LATER)
    assert offered(book) == []


def test_a_re_entry_skips_the_cooldown_that_stops_other_setups():
    book = B.mk_book(risk=RISK)
    stopped(book)
    again = B.mk_setup(tid="BTC:long:breakout:7")
    assert book.consider(again, B.mk_snap(), LATER).code == "cooldown"
    assert book.consider(B.mk_setup(kind="reentry"), B.mk_snap(), LATER) is None


def test_decide_all_adds_each_books_own_re_entry():
    on, off = B.mk_book(risk=RISK), B.mk_book()
    for book in (on, off):
        stopped(book)
    built = B.mk_setup(kind="reentry")
    decide_all([on, off], [], {"BTC": B.mk_snap(ts=LATER)}, LATER, ["BTC"], reenter=lambda snap, *a: built)
    assert on.pending["BTC"].setup.kind == "reentry" and not off.pending


def test_a_book_left_out_of_open_books_goes_back_into_nothing():
    pcfg = perps_section_config({"risk": RISK, "open_books": ["ride"]})
    books = [B.Book(B.variant_config(pcfg, name), pcfg, store=B.FakeStore(), clock=lambda: 0.0)
             for name in ("base", "ride")]
    for book in books:
        stopped(book)
    built = B.mk_setup(kind="reentry")
    decide_all(books, [], {"BTC": B.mk_snap(ts=LATER)}, LATER, ["BTC"], reenter=lambda snap, *a: built)
    off, on = books
    assert off.pending == {} and on.pending["BTC"].setup.kind == "reentry"


@pytest.mark.parametrize("risk", [{"reentry_max": -1}, {"reentry_max": 1.5}, {"reentry_window_min": 0}])
def test_unusable_settings_are_refused(risk):
    with pytest.raises(ValueError):
        perps_section_config({"risk": risk})


# --- the strategy: the price closing back past the stopped entry ------------------------------------------

def back_over(level=100.6, stopped_px=99.0, ago=120, **snap):
    w = S.breakout_long()
    s = S.snap(**snap)
    return Strategy(S.SCFG, S.RCFG, S.COSTS).reentry(s, w.store(), "long", level, stopped_px, s.ts - ago), s


def test_a_close_back_over_the_entry_is_a_re_entry_with_its_stop_behind_the_shakeout():
    setup, snap = back_over()
    assert (setup.kind, setup.side, setup.level) == ("reentry", "long", 100.6)
    assert setup.stop < 99.0
    assert not setup.blockers
    assert passes_variant(setup, snap, {**S.SCFG, "kinds": ["breakout"], "min_score": 0, "min_rr": 0.0},
                          "America/Los_Angeles") is None


def test_no_re_entry_before_the_price_is_back_or_once_it_was_already_over():
    assert back_over(level=1000.0)[0] is None
    assert back_over(level=1.0)[0] is None


def test_no_re_entry_on_a_bar_that_closed_before_the_stop():
    assert back_over(ago=-60)[0] is None


def test_a_trend_that_turned_blocks_the_re_entry():
    assert "bias" in back_over(bias=-0.5)[0].blockers


# --- the coin list ----------------------------------------------------------------------------------------

def test_every_coin_has_everything_the_desk_needs():
    from ctmc.alerts import _PERPS_DP
    from ctmc.perps.charts import DECIMALS
    from ctmc.perps.models import BINANCE_SYMBOL, BYBIT_SYMBOL, OKX_CONTRACT, OKX_SYMBOL, SYMBOLS
    p = perps_section_config({})
    for table in (BINANCE_SYMBOL, BYBIT_SYMBOL, OKX_SYMBOL, OKX_CONTRACT, DECIMALS, _PERPS_DP, p["max_leverage"],
                  p["maintenance_margin"], p["strategy"]["tick"], p["strategy"]["liq_climax_floor_usd"]):
        assert set(table) == set(SYMBOLS)
    for sym in SYMBOLS:                              # half the initial margin at the venue's ceiling
        assert p["maintenance_margin"][sym] == pytest.approx(0.5 / p["max_leverage"][sym])


def test_the_hourly_message_lists_the_biggest_movers_only(monkeypatch):
    from types import SimpleNamespace

    from ctmc import desk
    coins = [f"C{i}" for i in range(12)]
    rows = {sym: {"price": 1.0, "chg_1h": i / 1000, "regime": "trend"} for i, sym in enumerate(coins)}
    monkeypatch.setattr(desk, "_market", lambda ctx: rows)
    monkeypatch.setattr(desk, "_market_row", lambda ctx, sym: rows[sym])
    lines = desk._short_market(SimpleNamespace(pcfg={"symbols": coins})).split("\n")
    assert [x.split()[0] for x in lines[1:]] == coins[-8:]


def test_a_book_that_follows_another_goes_back_in_only_while_that_book_still_holds_the_side():
    pcfg = perps_section_config({"risk": RISK, "guides": {"base": "ride"}})
    built = B.mk_setup(kind="reentry")

    def stopped_follower():
        base, ride = (B.Book(B.variant_config(pcfg, name), pcfg, store=B.FakeStore(), clock=lambda: 0.0)
                      for name in ("base", "ride"))
        B.book_module.link_guides([base, ride], pcfg)
        B.open_long(ride)                                   # the book that is followed is long BTC
        stopped(base)                                       # base went long with it and was stopped out
        return base, ride

    def again(base):
        return decide_all([base], [], {"BTC": B.mk_snap(ts=LATER)}, LATER, ["BTC"], reenter=lambda snap, *a: built)

    base, ride = stopped_follower()
    assert again(base) == [] and base.pending["BTC"].setup.kind == "reentry"
    base, ride = stopped_follower()
    ride.close("BTC", 99_000.0, B.NOW + 300, "manual")      # the followed book is out: nothing to go back into
    (d,) = again(base)
    assert (d.code, d.reason) == ("guide", "the ride book holds no BTC trade") and not base.pending
