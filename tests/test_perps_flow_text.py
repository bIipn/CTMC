"""What the "follow the buyers" account says in Telegram: the messages as things happen (ctmc/alerts.py) and its
place in the hourly report (ctmc/desk.py)."""
from __future__ import annotations

from ctmc import alerts
from ctmc.perps.models import EXIT_REASONS, ClosedTrade, Position

T = 1_798_000_000.0
DAY = 86400


def position(coin="HYPE", side="long", usd=260.0, px=65.0) -> Position:
    return Position(id=f"flow-{coin}-1", variant="flow", symbol=coin, side=side, opened_at=T, entry=px, qty=usd / px,
                    leverage=2.6, margin=100.0, stop=None, initial_stop=None, liq_price=None, r_usd=None, r_dist=None,
                    stop_reason="", kind="flow", score=0.98)


def closed(coin="SOL", side="long", net=34.1, reason="rank_left", partial=False) -> ClosedTrade:
    return ClosedTrade(id=f"flow-{coin}-1", variant="flow", symbol=coin, side=side, opened_at=T - 5 * DAY, closed_at=T,
                       entry=60.0, exit=62.0, qty=4.0, leverage=2.5, margin=100.0, gross=net, fees=0.0, funding=0.0,
                       net=net, r_multiple=None, reason=reason, score=0.9, kind="flow", partial=partial)


# --- as it happens ----------------------------------------------------------------------------------

def test_the_days_trades_are_one_neat_message():
    text = alerts.flow_trades([position(), position("ZEC", usd=180.0), position("WIF", "short", usd=240.4)],
                              [closed(), closed("DOGE", "short", net=-12.0), closed("PUMP", net=41.0, reason="cut_back",
                                                                                    partial=True)],
                              2512.4, 10, 9)
    assert text == ("<b>Follow the buyers</b> · today's trades\n"
                    "🟢 New longs · HYPE $260 · ZEC $180\n"
                    "🔴 New shorts · WIF $240\n"
                    "✅ Closed · SOL long +$34.10\n"
                    "❌ Closed · DOGE short -$12.00\n"
                    "✂️ Cut back · PUMP long +$41.00\n"
                    "10 longs, 9 shorts · account $2,512.40")


def test_a_day_without_a_change_says_so():
    assert alerts.flow_trades([], [], 2512.4, 10, 10) == (
        "<b>Follow the buyers</b> · nothing to change today\n10 longs, 10 shorts · account $2,512.40")


def test_a_squeezed_short_cut_back():
    assert alerts.flow_cut(closed("PUMP", "short", net=-31.2, reason="cut_back", partial=True), 251.7) == (
        "✂️ <b>Follow the buyers</b> · PUMP short had grown to twice its size, cut back to $252 · -$31.20")


def test_shorts_whose_profit_is_taken():
    one = closed("WIF", "short", net=61.2, reason="take_profit")
    one.exit = one.entry * 0.75
    assert alerts.flow_closed("take_profit", [one], 2561.0) == (
        "\N{MONEY BAG} <b>Follow the buyers</b> · WIF -25%: the short's profit is taken\n"
        "1 trade closed, +$61.20 · account $2,561.00")
    two = closed("PUMP", "short", net=80.0, reason="take_profit")
    two.exit = two.entry * 0.69
    assert alerts.flow_closed("take_profit", [one, two], 2641.0) == (
        "\N{MONEY BAG} <b>Follow the buyers</b> · WIF -25%, PUMP -31%: the shorts' profit is taken\n"
        "2 trades closed, +$141.20 · account $2,641.00")


def test_a_liquidated_account():
    assert alerts.flow_closed("liquidation", [closed(net=-700.0), closed("WIF", net=-500.0)], 1300.0) == (
        "💥 <b>Follow the buyers</b> · LIQUIDATED: the account no longer covered its margin\n"
        "2 trades closed, -$1,200.00 · account $1,300.00")


def test_a_coin_that_leaves_hyperliquid():
    assert alerts.flow_closed("delisted", [closed("RNDR", net=3.0)], 2503.0) == (
        "👋 <b>Follow the buyers</b> · RNDR leaves Hyperliquid\n1 trade closed, +$3.00 · account $2,503.00")


def test_an_account_closed_for_lack_of_numbers():
    assert alerts.flow_closed("risk_off", [closed(net=3.0)] * 3, None) == (
        "⛔ <b>Follow the buyers</b> · no new ranking for days, so nothing is held any more\n"
        "3 trades closed, +$9.00 · account n/a")


def test_a_day_whose_numbers_are_late():
    assert alerts.flow_late(20_813) == (
        "⏳ <b>Follow the buyers</b> · no trades yet today, Binance's numbers for Dec 26 are late. "
        "What it holds stays as it is.")


def test_a_first_start_that_cannot_read_its_numbers():
    assert alerts.flow_unread("data.binance.vision answered HTTP 403 <b>") == (
        "⏳ <b>Follow the buyers</b> · no trades yet, it cannot read the numbers it ranks by. It keeps trying.\n"
        "data.binance.vision answered HTTP 403 &lt;b&gt;")
    assert alerts.flow_unread("") == (
        "⏳ <b>Follow the buyers</b> · no trades yet, it cannot read the numbers it ranks by. It keeps trying.")


def test_a_coins_name_cannot_break_the_message():
    assert "<i>" not in alerts.flow_trades([position("<i>x")], [], 2500.0, 1, 0)


# --- reasons ----------------------------------------------------------------------------------------

def test_every_exit_reason_has_words():
    from ctmc import desk
    assert {"rank_left", "cut_back", "delisted"} <= set(EXIT_REASONS)
    for words in (alerts.EXIT_WORDS, desk._EXIT_LONG, desk._EXIT_SHORT):
        assert set(words) == set(EXIT_REASONS)
    assert all(len(text) <= 13 for text in desk._EXIT_SHORT.values())        # the width of its column
