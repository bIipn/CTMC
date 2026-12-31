"""Settings for the perps paper desk: defaults, books and validation.

config.yaml may hold a `perps:` section; it is laid over PERPS_DEFAULTS key by key (lists and
plain values replace). Each book (variant) is the base `risk`, `strategy` and `exits` sections
with that book's overrides laid on top. Every book trades the same signals in its own simulated
account, and each differs from `base` in one setting, so a difference in results has one cause.
A book set to false in config.yaml is removed.
"""
from __future__ import annotations

import copy
import math
import re

from ctmc.perps.models import (ENTRY_MODES, EVENT_KINDS, FILTER_BLOCKERS, REGIMES, SETUP_KINDS,
                               STOP_BASES, SWING_TFS, SYMBOLS, TIMEFRAMES)

BAR_VENUES: tuple[str, ...] = ("binance", "hyperliquid")
LIQ_VENUES: tuple[str, ...] = ("binance", "bybit", "okx")
# Strategy keys a book may override: the signal is computed once for all books, so a book may
# only change how it filters and enters, never how setups are found or scored.
PASS_KEYS: frozenset[str] = frozenset({
    "min_score", "kinds", "require_confirm", "min_volume_z", "hours_pt", "ignore_blockers",
    "entry_mode", "retest_minutes", "stop_basis", "min_rr"})


def _long_hold_book(kind: str) -> dict:
    """The pinned settings of a long-hold book: it trades one long-hold kind on that kind's own stop and
    trails on that kind's bars. Everything else is the same in each of them."""
    tf = SWING_TFS[kind]
    return {
        "strategy": {"kinds": [kind], "stop_basis": tf, "min_score": 0, "min_rr": 0,
                     "ignore_blockers": ["bias", "leader", "structure", "daily", "regime", "extension",
                                         "chase", "funding"],
                     "require_confirm": False, "min_volume_z": None, "hours_pt": None,
                     "entry_mode": "market"},
        "risk": {"size_mode": "fit_leverage", "margin_usd": 100.0,
                 "leverage_ladder": [10, 8, 6, 5, 4, 3, 2.5, 2, 1.5, 1.2, 1], "max_loss_usd": 20.0,
                 "risk_by_score": [], "min_notional_usd": 100.0, "liq_buffer": 2.0,
                 "max_open_positions": 8, "max_same_direction": 8,
                 "cluster_risk_usd": 200.0, "daily_loss_usd": 400.0,      # above 8 x $20: the 8 slots are the limit
                 "cooldown_after_loss_min": 0, "reentry_max": 0, "losing_streak_pause": [3, 0]},
        "exits": {"breakeven_at_r": None, "trail_mode": "chandelier", "trail_after_r": 0.1,
                  "trail_atr_mult": 10.0, "trail_tf": tf, "min_trail_atr": 0.0, "min_trail_r": 1.0,
                  "flip_tighten_atr": None, "partial_at": None, "max_hold_h": None,
                  "max_hold_trailing_h": None, "time_stop_h": None, "event_policy": "hold"},
    }


# What perps.fresh_start may be: it names a folder (fresh.py), and YAML reads a bare 07 as the number 7.
FRESH_MARK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")

PERPS_DEFAULTS: dict = {
    "enabled": True,
    "setup": "",                                # the name of these settings (setups/README.md), shown in every report
    "open_books": None,                         # the books that may open trades; None = every book. A book left out
                                                # finishes the trades it holds and opens nothing new
    "guides": {},                               # book -> the book it follows: it takes a setup only on the side that
                                                # book holds in the coin (e.g. base: swing). {} = no book follows another
    "fresh_start": None,                        # None | a short word in quotes ("08"): once for each new value the
                                                # desk puts its record so far away (data/perps-archive/before-<value>)
                                                # and starts with every account at its starting money (fresh.py)
    # "Follow the buyers" (flow.py): a paper account of its own beside the books, traded once a day.
    "flow": {
        "enabled": False,
        "starting_equity": 2500.0,              # 20 trades of about $250, at least $100 down on each
        "refill_below_usd": 1000.0,             # worth less than this, open trades counted: it gets new paper money
        "refill_usd": 2500.0,
        "gross": 2.0,                           # dollars held, longs and shorts together, per dollar of equity
        "longs": 10,
        "shorts": 10,
        "top": 100,                             # only the most traded coins of the last 30 days take part
        "enter": 0.10,                          # open in the top or bottom tenth of the ranking ...
        "leave": 0.25,                          # ... and close once out of the top or bottom quarter
        "size_range": 2.0,                      # a calm coin gets up to twice the plain share, a wild one down to half
        "cut_back": 2.0,                        # a trade grown past twice its share is cut back to it
        "short_profit": 0.25,                   # a short is closed once its coin has fallen this far (0 = never) ...
        "short_rest_days": 5,                   # ... and the coin is left alone for this many days
        "min_age_days": 60,                     # a younger coin takes no part
        "min_day_usd": 100_000.0,               # dollars a day on Hyperliquid itself (the middle one of 7 days)
        "min_trade_usd": 100.0,
        "hour_utc": 15,                         # trade at this hour, on the numbers of the day before
        "stale_days": 4,                        # no new ranking for this long: close everything
    },
    "symbols": list(SYMBOLS),
    "timezone": "America/Los_Angeles",        # days, limits, reports and time-of-day studies
    "decision_tf": "5m",                        # setups are checked when a bar of this timeframe closes
    "decision_max_delay_s": 10,                 # a decision later than this after the bar closed opens nothing
    "grace_s": 2.0,                             # wait this long after a boundary before closing the 1m bar
    "post_exit_h": 4,                           # follow stopped trades this long to measure the move after
    "sources": {
        "bars": ["binance", "hyperliquid"],     # the first that answers is the bar venue for the whole run
        "liquidations": ["binance", "bybit", "okx"],   # all run at once; a source counts after 6 h connected
    },
    "venue_failover_s": 300,                    # stream and REST both down this long: move to the next venue
    "gap_buffer_s": 120,                        # retry a gap backfill this long before releasing buffered trades
    # a source refused for the region stays off until restart: no retry setting (6.14)
    # age limits per feed; liquidations have none: a source counts after 6 h connected (liq_since)
    "stale_after_s": {"trades": 30, "ctx": 60, "book": 45, "bar_1m": 150,
                      "calendar": 86400, "headlines": 1800, "polymarket": 900},
    # Hyperliquid ceilings, checked December 2026. Maintenance margin is half the initial margin at that ceiling.
    "max_leverage": {"BTC": 40, "ETH": 25, "SOL": 20, "DOGE": 10, "kPEPE": 10, "WIF": 5, "FARTCOIN": 5, "TRUMP": 10,
                     "HYPE": 10, "ZEC": 10, "XRP": 20, "NEAR": 10, "PUMP": 10, "ENA": 10, "ONDO": 10, "WLD": 10},
    "maintenance_margin": {"BTC": 0.0125, "ETH": 0.02, "SOL": 0.025, "DOGE": 0.05, "kPEPE": 0.05,
                           "WIF": 0.10, "FARTCOIN": 0.10, "TRUMP": 0.05, "HYPE": 0.05, "ZEC": 0.05, "XRP": 0.025,
                           "NEAR": 0.05, "PUMP": 0.05, "ENA": 0.05, "ONDO": 0.05, "WLD": 0.05},
    "costs": {
        "taker_fee": 0.0005,                    # conservative: Binance taker; Hyperliquid base is 0.00045
        "maker_fee": 0.0002,
        "entry_slippage_bps": 2.0,              # on top of half the spread when the book is known
        "stop_slippage_bps": 5.0,               # stops fill worse than entries
        "overshoot_frac": 0.3,                  # a bar that runs through the stop fills this share deeper
        "event_slip_mult": 3.0,                 # stop slippage multiplier inside high-impact windows
        "funding": True,
    },
    "risk": {
        "starting_equity": 1000.0,              # simulated USD per book
        "refill_below_usd": None,               # paper top-up when start + top-ups + realized falls under this
        "refill_usd": 1000.0,                   # size of one top-up; results never count it as profit
        "margin_usd": 100.0,                    # isolated margin per trade
        "size_mode": "fit_leverage",            # fit_leverage | fixed | fit_margin
        "leverage": 10,                         # fixed and fit_margin
        "leverage_ladder": [20, 10, 5],         # fit_leverage: the highest rung whose planned loss fits the cap
        "max_loss_usd": 15.0,                   # planned loss per trade, fees and slippage included
        "risk_by_score": [],                    # [[min score, loss cap usd], ...] ascending; [] = max_loss_usd
        "min_notional_usd": 500.0,
        "min_stop_pct": 0.0025,                 # tighter stops are noise
        "max_cost_share": 0.25,                 # fees and slippage may be at most this share of the planned loss
        "liq_buffer": 2.0,                      # the stop must sit at most half way to liquidation
        "max_open_positions": 3,
        "max_same_direction": 2,                # BTC, ETH and SOL move together
        "cluster_risk_usd": 30.0,               # same-direction open risk: two full-risk trades; a riding one frees its share
        "daily_loss_usd": 45.0,                 # realized loss plus open and pending risk per local day
        "cooldown_after_loss_min": 30,          # same symbol and side, after a loss of 0.25R or worse
        "reentry_max": 0,                       # go back in after a stopped-out loss, at most this often in a row
                                                # per symbol and side; 0 = off. No cooldown applies to it
        "reentry_window_min": 60,               # ... while the price closes back past the stopped entry this soon
        "losing_streak_pause": [3, 120],        # after 3 losses in a row (scratches skipped), pause 120 minutes
    },
    "strategy": {
        "min_score": 60,
        "kinds": ["breakout", "pullback", "reclaim"],
        "bias_min": 0.40,                       # higher-timeframe agreement needed to trade that side
        "min_htf_coverage": 0.8,                # share of trend weight that must be known
        "trend_weights": {"1w": 1, "1d": 2, "4h": 2, "1h": 3, "15m": 1},
        "flip_tf": "1h",                        # an open trade's stop tightens when this trend turns against it
        "pullback_trend_tf": "1h",              # a pullback needs this trend on its side
        "wick_tf": "15m",                       # context checks the last closed bar of this timeframe for a wick
        "reclaim_swing_tf": "15m",              # swept swing points come from this timeframe
        "reclaim_wick": None,                   # a rejection wick of this share of the bar, on 1.5x volume, confirms
                                                # a reclaim (decision bar or last 5m bar); None = off
        "leaders": {},                          # coin -> the coin it follows, e.g. WIF: SOL
        "leader_weight": 0.4,                   # share of a follower's trend that is its leader's trend
        "leader_push_atr": 0.5,                 # leader's 5-minute move, in its ATR(15m), that blocks the other side
        "trend_ema": {"1w": [10, 20]},          # timeframes not listed use ema_fast / ema_slow
        "ema_fast": 20,
        "ema_slow": 50,
        "allowed_regimes": {"breakout": ["trend"], "pullback": ["trend"],
                            "reclaim": ["trend", "range"], "donchian": ["trend", "range"],
                            "reentry": ["trend", "range", "unknown"],
                            "swing": ["trend", "range", "chop", "unknown"],
                            "swing1h": ["trend", "range", "chop", "unknown"]},
        "breakout_lookback_h": 4,               # level breakouts: Donchian of the last 4 hours
        "base_max_atr": 2.5,                    # a Donchian level needs a base no wider than this x ATR(1h)
        "breakout_lookback": 12,                # donchian kind: decision bars (12 x 5m = the last hour)
        "swing_lookback": 30,                   # swing kind: a 4h bar closes beyond the extreme of this many 4h
                                                # bars before it (30 x 4h = five days)
        "swing_stop_atr": 3.0,                  # ... and its stop sits this many ATR(4h) from the price
        "swing1h_lookback": 120,                # swing1h kind: the same rule on 1h bars (120 x 1h = the same five days)
        "swing1h_stop_atr": 3.0,                # ... and its stop sits this many ATR(1h) from the price
        "chase_atr": 0.75,                      # a breakout entry further than this x ATR(15m) past the level is a chase
        "trigger_ttl_h": 4,                     # a used trigger id re-arms after this long
        "stop_basis": "15m",                    # 15m | 5m | 4h | 1h (4h and 1h: the stops of the swing and
                                                # swing1h kinds, the only kinds with one)
        "stop_min_atr": 1.0,                    # noise floor for 15m stops, in ATR(15m)
        "max_extension_atr": 2.5,               # blocked when stretched this far past the 24h VWAP in the trade's direction, in ATR(1h)
        "min_rr": 2.0,                          # room to the next level, in multiples of the stop distance
        "require_confirm": False,               # taker flow and participation must both score >= 0.5
        "min_volume_z": None,                   # None = scored, not required
        "funding_crowded_8h": 0.0005,           # 0.05% per 8h against the trade counts as crowded
        "liq_climax_floor_usd": {"BTC": 1_000_000.0, "ETH": 500_000.0, "SOL": 250_000.0,
                                 "DOGE": 100_000.0, "kPEPE": 50_000.0, "WIF": 25_000.0,
                                 "FARTCOIN": 25_000.0, "TRUMP": 50_000.0, "HYPE": 100_000.0,
                                 "ZEC": 100_000.0, "XRP": 100_000.0, "NEAR": 50_000.0, "PUMP": 25_000.0,
                                 "ENA": 50_000.0, "ONDO": 25_000.0, "WLD": 25_000.0},   # 5-min totals
        "tick": {"BTC": 1.0, "ETH": 0.1, "SOL": 0.01, "DOGE": 0.00001, "kPEPE": 0.000001,
                 "WIF": 0.0001, "FARTCOIN": 0.00001, "TRUMP": 0.0001, "HYPE": 0.01, "ZEC": 0.1, "XRP": 0.0001,
                 "NEAR": 0.001, "PUMP": 0.000001, "ENA": 0.00001, "ONDO": 0.00001, "WLD": 0.0001},   # level rounding for trigger ids
        "hours_pt": None,                       # [start, end) local hours, None = around the clock
        "ignore_blockers": [],                  # filter blocker codes this book ignores
        "entry_mode": "market",                 # market | retest (breakouts wait for a retest of the level)
        "retest_minutes": 30,
        "news_guard": "observe",                # off | observe | enforce
        "polymarket": "observe",                # off | observe
        "weights": {"trend": 30, "setup": 25, "flow": 15, "participation": 10,
                    "positioning": 10, "context": 10},
    },
    "exits": {
        "breakeven_at_r": 1.5,                  # None = never; also needs breakeven_min_atr and a 15m swing
        "breakeven_min_atr": 1.0,               # in ATR(15m)
        "breakeven_needs_swing": True,          # a confirmed 15m higher low (lower high) beyond entry
        "be_after_partial": False,              # breakeven only after the partial filled
        "trail_mode": "chandelier",             # chandelier | swing
        "trail_after_r": 1.0,
        "trail_atr_mult": 3.0,                  # chandelier distance in ATR(trail_tf)
        "trail_tf": "15m",                      # 5m | 15m | 1h | 4h
        "min_trail_atr": 1.5,                   # chandelier floor in ATR(15m)
        "min_trail_r": 0.75,                    # chandelier floor in R
        "flip_tighten_atr": 1.0,                # distance after the 1h trend turns against the position;
                                                # None = a trend turn changes nothing
        "partial_at": None,                     # None | "level" (the setup's target) | a number of R
        "partial_pct": 0.5,
        "partial_fallback_r": 2.0,              # partial_at "level" with no target (open sky): take it at this many R
        "max_hold_h": 4,                        # positions still at risk close after this long
        "max_hold_trailing_h": 12,              # with an active trail or a real breakeven: the owner's "let winners
                                                # ride", a hypothesis tested against the quick book (4 h)
        "time_stop_h": None,                    # optional laggard exit on current R
        "time_stop_min_r": 0.5,
        "event_policy": "protect",              # protect (stop to breakeven) | flatten | hold
        "event_exit_min": 15,                   # act this many minutes before a high-impact window
    },
    "regime": {"trend_adx": 22, "trend_er": 0.30, "range_adx": 18, "chop_er": 0.15, "chop_wick": 0.55},
    "events": {
        "windows_min": {"FOMC": [30, 90], "CPI": [30, 30], "NFP": [30, 30], "PCE": [30, 30],
                        "PPI": [15, 15], "other": [15, 15]},
        "fixed_windows_et": [["08:25", "08:50"], ["13:55", "14:45"]],   # weekdays, when no calendar is known
        "file": "ctmc/perps/data/us_events.csv",
    },
    "volume_baseline": {"weekday_samples": 10, "weekend_samples": 8, "min_samples": 5,
                        "tz": None},            # slot time zone; None = timezone (Pacific follows the US session)
    "backtest": {"warmup_days": 60, "min_mem_gib": 2.0},
    "retention_days": {"decisions": 90, "bars_1m": 120, "ctx": 120, "other": 400},
    "variants": {
        "base": {},
        "loose": {"strategy": {"ignore_blockers": ["regime", "structure", "daily"], "min_score": 55,
                               "kinds": ["breakout", "pullback", "reclaim", "donchian"]}},
        "score70": {"strategy": {"min_score": 70}},
        "score80": {"strategy": {"min_score": 80}},
        "confirm": {"strategy": {"require_confirm": True}},
        "stop5m": {"strategy": {"stop_basis": "5m"}, "risk": {"max_cost_share": 0.45}},
        "retest": {"strategy": {"entry_mode": "retest"}},
        "no_be": {"exits": {"breakeven_at_r": None}},
        "quick": {"exits": {"max_hold_trailing_h": 4}},
        "ride": {"exits": {"max_hold_trailing_h": 48}},
        "fixed10": {"risk": {"size_mode": "fixed", "leverage": 10}},
        "conviction": {"risk": {"risk_by_score": [[60, 10.0], [72, 15.0], [84, 25.0]]}},
        "scale": {"exits": {"partial_at": "level", "partial_pct": 0.5, "be_after_partial": True}},
        "flat_events": {"exits": {"event_policy": "flatten"}},
        "night": {"strategy": {"hours_pt": [0, 4]}},
        # The long-hold book: its own slow strategy, not a variant of base. It buys a 4h close above the
        # highest high of the 30 4h bars before it (and sells the mirror), puts the stop 3 ATR(4h) away and
        # then only trails it 10 ATR(4h) behind the best price: no breakeven, no time limit, no exit on a
        # trend turn or an event, so a trade lasts days to months. The size is $100 of margin at the highest
        # rung whose loss at the stop fits $20, up to 8 trades at once. Every setting these rules rest on is
        # pinned (_long_hold_book), so retuning base never changes this book. Where the rules come from, and
        # what they did over six years of history: research/long_hold.py and setups/README.md.
        "swing": _long_hold_book("swing"),
        # The same rule read on 1h bars, with its own money: a 1h close beyond the 120 1h bars before it (the
        # same five days), the stop 3 ATR(1h) away, the trail 10 ATR(1h) behind the best price. Its stop and
        # trail sit about half as far as the 4h book's, so it trades about three times as often and holds
        # for days rather than weeks.
        "swing1h": _long_hold_book("swing1h"),
    },
    "report": {
        "chart": True,
        "chart_tf": "15m",
        "chart_hours": 24,
        "meme_watchlist": {},                   # symbol -> mint, shown with 1h and 24h moves
        "mover_h1_pct": 5.0,                    # the report marks a watchlist coin as a mover from here
        "mover_h24_pct": 15.0,
    },
    "alerts": {                                 # instant Telegram messages between the hourly reports
        "enabled": True,
        "poll_s": 300,                          # DexScreener for the meme watchlist every 5 minutes
        "meme_h1_pct": 10.0,                    # a watchlist coin moving this much in 1h sends an alert
        "meme_h24_pct": 30.0,
        "perps_h1_pct": 3.0,                    # BTC, ETH or SOL moving this much in 1h
        "cooldown_h": 2.0,                      # once per coin and direction in this many hours
        "trade_books": ["base"],                # books whose paper opens and closes are sent as they happen
        "max_per_hour": 8,                      # never more alerts than this in one hour
        "explain": False,                       # the journal keeps the why; Telegram trade pings stay one line
        "meme_perp_h1_pct": 8.0,                # a meme perp moving this much in 1h sends an alert
    },
    "news": {
        "calendar_url": "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        "calendar_poll_s": 21600,
        "rss": ["https://www.coindesk.com/arc/outboundfeeds/rss/",
                "https://cointelegraph.com/rss",
                "https://decrypt.co/feed"],
        "rss_poll_s": 300,
        "max_items": 400,
    },
    "polymarket": {
        "url": "https://gamma-api.polymarket.com/markets/keyset",
        "poll_s": 300,
        "groups": {
            "fed": ["fed ", "fomc", "interest rate", "rate cut", "powell"],
            "btc": ["bitcoin", "btc"],
            "eth": ["ethereum", "eth "],
            "sol": ["solana", "sol "],
            "macro": ["recession", "cpi", "inflation"],
        },
        "keep_per_group": 5,
    },
}

_SECTIONS = ("risk", "strategy", "exits")

# Maps whose keys are data (timeframes, symbols, kinds, coins, groups) rather than setting names.
# Their keys are checked by validate() where a fixed list exists; elsewhere any string key is allowed.
FREE_MAPS: frozenset[tuple[str, ...]] = frozenset({
    ("strategy", "leaders"), ("strategy", "trend_weights"), ("strategy", "trend_ema"), ("strategy", "allowed_regimes"),
    ("strategy", "liq_climax_floor_usd"), ("strategy", "tick"), ("strategy", "weights"),
    ("events", "windows_min"), ("max_leverage",), ("maintenance_margin",), ("guides",),
    ("report", "meme_watchlist"), ("polymarket", "groups"),
})


def merge(base: dict, over: dict | None) -> dict:
    """A new dict: `over` laid over `base`. Lists and plain values replace; None keeps the base
    only where the base holds a section (a dict)."""
    out = copy.deepcopy(base)
    for key, value in (over or {}).items():
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key] = merge(out[key], value)
        elif not (isinstance(out.get(key), dict) and value is None):
            out[key] = copy.deepcopy(value)
    return out


def _check_known(over, defaults: dict, path: tuple[str, ...] = (), prefix: str = "") -> None:
    """Reject setting names that PERPS_DEFAULTS does not have at the same path (a typo would
    otherwise run a different experiment than the one registered in docs/PERPS_SPEC.md section 7).
    `prefix` goes in front of the names in messages ("variants.no_be." inside a book)."""
    if not isinstance(over, dict):
        return
    for key, value in over.items():
        here = path + (key,)
        name = prefix + ".".join(str(p) for p in here)
        if path in FREE_MAPS:
            if not isinstance(key, str):
                raise ValueError(f"perps setting {prefix}{'.'.join(path)} keys must be strings, got {key!r}")
            continue
        if here == ("variants",):
            if value is None:
                continue
            if not isinstance(value, dict):
                raise ValueError("perps setting variants must map book names to overrides")
            for book, book_over in value.items():
                if book not in defaults["variants"]:
                    raise ValueError(f"perps book {book!r} is not registered: the book list is fixed in "
                                     f"ctmc/perps/config.py (docs/PERPS_SPEC.md section 7); set a book to "
                                     f"false to remove it")
                if book_over is False or book_over is None:
                    continue
                if not isinstance(book_over, dict):
                    raise ValueError(f"perps variant {book} must be a mapping of sections, or false to remove it")
                for section, sec_over in book_over.items():
                    if section not in _SECTIONS:
                        raise ValueError(f"perps variant {book} has unknown section {section!r}")
                    if section == "strategy":
                        continue            # checked against PASS_KEYS in validate()
                    _check_known(sec_over, defaults[section], (section,), f"variants.{book}.")
            continue
        if key not in defaults:
            raise ValueError(f"perps setting {name} is unknown")
        if isinstance(defaults[key], dict) and value is not None:
            if not isinstance(value, dict):
                raise ValueError(f"perps setting {name} must be a mapping")
            _check_known(value, defaults[key], here, prefix)


def perps_section_config(section: dict | bool | None) -> dict:
    """The validated perps settings from a bare perps section.

    None, {} or True mean all defaults; False means the desk is switched off ({"enabled": False}
    over the defaults). Anything else that is not a mapping is an error."""
    if section is False:
        section = {"enabled": False}
    elif section is None or section is True:
        section = {}
    elif not isinstance(section, dict):
        raise ValueError(f"perps section must be a mapping, true, false or empty, got {type(section).__name__}")
    _check_known(section, PERPS_DEFAULTS)
    out = merge(PERPS_DEFAULTS, section)
    out["variants"] = {name: over for name, over in out["variants"].items() if over is not False}
    validate(out)
    return out


def perps_config(cfg: dict | None) -> dict:
    """The validated perps settings from a loaded config.yaml: its `perps` section over the defaults."""
    return perps_section_config((cfg or {}).get("perps"))


def variant_config(pcfg: dict, name: str) -> dict:
    """{"name", "risk", "strategy", "exits"} for one book: base sections plus its overrides."""
    if name not in pcfg["variants"]:
        raise KeyError(f"unknown perps variant {name!r}")
    over = pcfg["variants"][name] or {}
    out = {"name": name}
    for section in _SECTIONS:
        out[section] = merge(pcfg[section], over.get(section))
    return out


def variants(pcfg: dict) -> list[dict]:
    return [variant_config(pcfg, name) for name in pcfg["variants"]]


def cost_frac(costs: dict, spread_frac: float | None = None) -> float:
    """Round-trip cost of a stopped trade as a fraction of notional: two taker fees, entry and stop
    slippage, and the spread when it is known (docs/PERPS_SPEC.md 6.8; risk.py re-exports it)."""
    return (2.0 * costs["taker_fee"] + (costs["entry_slippage_bps"] + costs["stop_slippage_bps"]) / 1e4
            + (spread_frac or 0.0))


def cost_floor(costs: dict, max_cost_share: float, spread_frac: float | None = None) -> float:
    """The smallest stop distance, as a fraction of the entry, at which costs stay within
    max_cost_share of the planned loss, with 2% headroom (docs/PERPS_SPEC.md 6.7 and 6.8).

    planned loss / notional is about d + stop slippage + 2 x taker fee, and cost / notional is about
    cost_frac, so cost_r <= max_cost_share needs d >= cost_frac / max_cost_share - (2 x taker +
    stop slippage). At the default costs and max_cost_share 0.25 that is 0.54%."""
    floor = cost_frac(costs, spread_frac) / max_cost_share - (2.0 * costs["taker_fee"]
                                                               + costs["stop_slippage_bps"] / 1e4)
    return max(0.0, floor * 1.02)


def _num(value, name: str, lo: float | None = None, hi: float | None = None, allow_none: bool = False,
         strict_lo: bool = False) -> None:
    if value is None and allow_none:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"perps setting {name} must be a finite number, got {value!r}")
    try:
        finite = math.isfinite(value)
    except OverflowError:               # a YAML integer of hundreds of digits: no float holds it
        raise ValueError(f"perps setting {name} must be a finite number, got an integer too large "
                         f"for a float") from None
    if not finite:
        raise ValueError(f"perps setting {name} must be a finite number, got {value!r}")
    if lo is not None and (value < lo or (strict_lo and value == lo)):
        raise ValueError(f"perps setting {name} must be {'>' if strict_lo else '>='} {lo}, got {value!r}")
    if hi is not None and value > hi:
        raise ValueError(f"perps setting {name} must be <= {hi}, got {value!r}")


def _int(value, name: str, lo: int | None = None, hi: int | None = None) -> None:
    """Counts and minutes: a whole number (2.5 positions or 7.5 minutes is a typo, not a setting)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"perps setting {name} must be a whole number, got {value!r}")
    _num(value, name, lo, hi)


def _url(value, name: str) -> None:
    if not (isinstance(value, str) and value.startswith("https://") and len(value) <= 500):
        raise ValueError(f"perps setting {name} must be an https:// URL, got {value!r}")


def _choice(value, name: str, allowed) -> None:
    if value not in allowed:
        raise ValueError(f"perps setting {name} must be one of {sorted(allowed)}, got {value!r}")


def _subset(values, name: str, allowed, nonempty: bool = False) -> None:
    if not isinstance(values, list) or (nonempty and not values):
        raise ValueError(f"perps setting {name} must be a {'non-empty ' if nonempty else ''}list")
    bad = [v for v in values if not isinstance(v, str) or v not in allowed]     # a nested list is no value
    if bad or len(set(values)) != len(values):
        raise ValueError(f"perps setting {name} must hold distinct values from {sorted(allowed)}, got {values!r}")


def _check_guides(guides, books) -> None:
    """guides maps a book to the book it follows. Both are kept books, no book follows itself, and a book that
    is followed follows none: one step only, so it never matters in which order the books decide."""
    if not (isinstance(guides, dict) and all(
            isinstance(k, str) and isinstance(v, str) and k in books and v in books and k != v and v not in guides
            for k, v in guides.items())):
        raise ValueError(f"perps setting guides must map a book to another book that follows none, both from "
                         f"{sorted(books)}, got {guides!r}")


def _hours(value, name: str) -> None:
    if value is None:
        return
    if not (isinstance(value, list) and len(value) == 2):
        raise ValueError(f"perps setting {name} must be [start, end) or null")
    for h in value:
        _num(h, name, 0, 24)


# A clock time "HH:MM", 00:00 to 23:59 (ASCII digits only).
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _clock(value, end: bool = False) -> bool:
    """True for "HH:MM" text; an end may also be "24:00", the end of the day."""
    return isinstance(value, str) and (_CLOCK.fullmatch(value) is not None or (end and value == "24:00"))


def _check_sections(risk: dict, strategy: dict, exits: dict, pcfg: dict, where: str) -> None:
    top = max(pcfg["max_leverage"][sym] for sym in SYMBOLS)
    _num(risk["starting_equity"], f"{where}risk.starting_equity", 0, strict_lo=True)
    _num(risk["margin_usd"], f"{where}risk.margin_usd", 0, strict_lo=True)
    _num(risk["refill_below_usd"], f"{where}risk.refill_below_usd", 0, allow_none=True, strict_lo=True)
    _num(risk["refill_usd"], f"{where}risk.refill_usd", 1)
    if risk["refill_below_usd"] is not None and risk["refill_below_usd"] > risk["starting_equity"]:
        raise ValueError(f"perps setting {where}risk.refill_below_usd must not exceed starting_equity")
    _choice(risk["size_mode"], f"{where}risk.size_mode", ("fit_leverage", "fixed", "fit_margin"))
    _num(risk["leverage"], f"{where}risk.leverage", 1, top)
    ladder = risk["leverage_ladder"]
    if not (isinstance(ladder, list) and ladder):
        raise ValueError(f"perps setting {where}risk.leverage_ladder must be a non-empty list")
    for rung in ladder:
        _num(rung, f"{where}risk.leverage_ladder", 1, top)
    if any(a <= b for a, b in zip(ladder, ladder[1:])):
        raise ValueError(f"perps setting {where}risk.leverage_ladder must descend")
    _num(risk["max_loss_usd"], f"{where}risk.max_loss_usd", 0, strict_lo=True)
    if not isinstance(risk["risk_by_score"], list):
        raise ValueError(f"perps setting {where}risk.risk_by_score must be a list of [min score, loss cap] rows "
                         f"([] for none), got {risk['risk_by_score']!r}")
    last = -math.inf
    for band in risk["risk_by_score"]:
        if not (isinstance(band, list) and len(band) == 2):
            raise ValueError(f"perps setting {where}risk.risk_by_score needs [min score, loss cap] rows")
        _num(band[0], f"{where}risk.risk_by_score score", 0, 100)
        _num(band[1], f"{where}risk.risk_by_score loss cap", 0, strict_lo=True)
        if band[0] <= last:
            raise ValueError(f"perps setting {where}risk.risk_by_score must ascend by score")
        last = band[0]
    _num(risk["min_notional_usd"], f"{where}risk.min_notional_usd", 0)
    _num(risk["min_stop_pct"], f"{where}risk.min_stop_pct", 0, 0.5)
    _num(risk["max_cost_share"], f"{where}risk.max_cost_share", 0, 1, strict_lo=True)
    _num(risk["liq_buffer"], f"{where}risk.liq_buffer", 1)
    _int(risk["max_open_positions"], f"{where}risk.max_open_positions", 1)
    _int(risk["max_same_direction"], f"{where}risk.max_same_direction", 1)
    _num(risk["cluster_risk_usd"], f"{where}risk.cluster_risk_usd", 0, strict_lo=True)
    _num(risk["daily_loss_usd"], f"{where}risk.daily_loss_usd", 0, strict_lo=True)
    _int(risk["cooldown_after_loss_min"], f"{where}risk.cooldown_after_loss_min", 0)
    _int(risk["reentry_max"], f"{where}risk.reentry_max", 0, 10)
    _int(risk["reentry_window_min"], f"{where}risk.reentry_window_min", 1, 1440)
    streak = risk["losing_streak_pause"]
    if not (isinstance(streak, list) and len(streak) == 2):
        raise ValueError(f"perps setting {where}risk.losing_streak_pause must be [losses, minutes]")
    _int(streak[0], f"{where}risk.losing_streak_pause[0]", 1)
    _int(streak[1], f"{where}risk.losing_streak_pause[1]", 0)
    floor = cost_floor(pcfg["costs"], risk["max_cost_share"])
    if floor > 0.05:
        raise ValueError(f"perps settings {where}risk.max_cost_share {risk['max_cost_share']} with these costs "
                         f"needs stops wider than {floor:.1%}: raise max_cost_share or lower the costs")
    if strategy["stop_basis"] == "5m" and risk["min_stop_pct"] < floor:
        raise ValueError(f"perps setting {where}risk.min_stop_pct {risk['min_stop_pct']:.2%} is below the cost "
                         f"floor {floor:.2%} for 5m stops: every setup would fail the cost check")

    _num(strategy["min_score"], f"{where}strategy.min_score", 0, 100)
    _subset(strategy["kinds"], f"{where}strategy.kinds", SETUP_KINDS, nonempty=True)
    _num(strategy["bias_min"], f"{where}strategy.bias_min", 0, 1)
    _num(strategy["min_htf_coverage"], f"{where}strategy.min_htf_coverage", 0, 1)
    weights = strategy["trend_weights"]
    if not isinstance(weights, dict) or not weights:
        raise ValueError(f"perps setting {where}strategy.trend_weights must map timeframes to weights")
    for tf, w in weights.items():
        _choice(tf, f"{where}strategy.trend_weights timeframe", TIMEFRAMES)
        _num(w, f"{where}strategy.trend_weights.{tf}", 0)      # 0 leaves the timeframe out of the trend
    if not any(weights.values()):
        raise ValueError(f"perps setting {where}strategy.trend_weights needs at least one weight above 0")
    _choice(strategy["flip_tf"], f"{where}strategy.flip_tf", ("5m", "15m", "1h", "4h"))
    _choice(strategy["pullback_trend_tf"], f"{where}strategy.pullback_trend_tf", ("5m", "15m", "1h", "4h"))
    _choice(strategy["wick_tf"], f"{where}strategy.wick_tf", ("5m", "15m"))
    _choice(strategy["reclaim_swing_tf"], f"{where}strategy.reclaim_swing_tf", ("5m", "15m"))
    _num(strategy["reclaim_wick"], f"{where}strategy.reclaim_wick", 0, 1, allow_none=True, strict_lo=True)
    for sym, lead in strategy["leaders"].items():
        _choice(sym, f"{where}strategy.leaders symbol", SYMBOLS)
        _choice(lead, f"{where}strategy.leaders.{sym}", SYMBOLS)
        if lead == sym:
            raise ValueError(f"perps setting {where}strategy.leaders.{sym} cannot be the coin itself")
    _num(strategy["leader_weight"], f"{where}strategy.leader_weight", 0, 1)
    _num(strategy["leader_push_atr"], f"{where}strategy.leader_push_atr", 0, strict_lo=True)
    for tf, pair in strategy["trend_ema"].items():
        _choice(tf, f"{where}strategy.trend_ema timeframe", TIMEFRAMES)
        shape = f"perps setting {where}strategy.trend_ema.{tf} must be [fast, slow] with 2 <= fast < slow"
        if not (isinstance(pair, list) and len(pair) == 2):
            raise ValueError(shape)
        for p in pair:                   # whole, finite periods (a period of hundreds of digits is a typo)
            _int(p, f"{where}strategy.trend_ema.{tf}", 2)
        if pair[0] >= pair[1]:
            raise ValueError(shape)
    for key in ("ema_fast", "ema_slow"):
        _int(strategy[key], f"{where}strategy.{key}", 2)
    if strategy["ema_fast"] >= strategy["ema_slow"]:
        raise ValueError(f"perps setting {where}strategy.ema_fast must be below ema_slow")
    regimes = strategy["allowed_regimes"]
    if not isinstance(regimes, dict) or set(regimes) != set(SETUP_KINDS):
        raise ValueError(f"perps setting {where}strategy.allowed_regimes must list every kind {list(SETUP_KINDS)}")
    for kind, allowed in regimes.items():
        _subset(allowed, f"{where}strategy.allowed_regimes.{kind}", REGIMES)
    # At most a day: with 1m decision bars a longer Donchian needs more closed bars than the 1m store keeps (1500).
    _num(strategy["breakout_lookback_h"], f"{where}strategy.breakout_lookback_h", 0, 24, strict_lo=True)
    _num(strategy["base_max_atr"], f"{where}strategy.base_max_atr", 0, strict_lo=True)
    _int(strategy["breakout_lookback"], f"{where}strategy.breakout_lookback", 2)
    # At most 250: a start seeds 300 closed bars of 4h and of 1h, and a longer window could not fire until
    # more had closed.
    for kind in SWING_TFS:
        _int(strategy[f"{kind}_lookback"], f"{where}strategy.{kind}_lookback", 2, 250)
        _num(strategy[f"{kind}_stop_atr"], f"{where}strategy.{kind}_stop_atr", 0, strict_lo=True)
    _num(strategy["chase_atr"], f"{where}strategy.chase_atr", 0, strict_lo=True)
    _num(strategy["trigger_ttl_h"], f"{where}strategy.trigger_ttl_h", 0, strict_lo=True)
    _choice(strategy["stop_basis"], f"{where}strategy.stop_basis", STOP_BASES)
    # A long-hold setup (swing, swing1h) carries its own stop (4h, 1h) and no other, and no other kind
    # carries one: a book set to one without the other would refuse every setup it was meant to trade
    # ("no stop for this basis").
    for kind, tf in SWING_TFS.items():
        if strategy["stop_basis"] == tf and strategy["kinds"] != [kind]:
            raise ValueError(f"perps setting {where}strategy.stop_basis {tf} is the {kind} kind's stop: "
                             f"{where}strategy.kinds must be [{kind}]")
    for kind, tf in SWING_TFS.items():
        if strategy["stop_basis"] != tf and kind in strategy["kinds"]:
            raise ValueError(f"perps setting {where}strategy.kinds lists {kind}, whose only stop is the {tf} one: "
                             f"set {where}strategy.stop_basis to {tf}")
    _num(strategy["stop_min_atr"], f"{where}strategy.stop_min_atr", 0)
    _num(strategy["max_extension_atr"], f"{where}strategy.max_extension_atr", 0, strict_lo=True)
    _num(strategy["min_rr"], f"{where}strategy.min_rr", 0)
    if not isinstance(strategy["require_confirm"], bool):
        raise ValueError(f"perps setting {where}strategy.require_confirm must be true or false")
    _num(strategy["min_volume_z"], f"{where}strategy.min_volume_z", allow_none=True)
    _num(strategy["funding_crowded_8h"], f"{where}strategy.funding_crowded_8h", 0)
    for key in ("liq_climax_floor_usd", "tick"):
        for sym in strategy[key]:
            _choice(sym, f"{where}strategy.{key} symbol", SYMBOLS)
        for sym in pcfg["symbols"]:
            _num(strategy[key].get(sym), f"{where}strategy.{key}.{sym}", 0, strict_lo=True)
    _hours(strategy["hours_pt"], f"{where}strategy.hours_pt")
    _subset(strategy["ignore_blockers"], f"{where}strategy.ignore_blockers", FILTER_BLOCKERS)
    _choice(strategy["entry_mode"], f"{where}strategy.entry_mode", ENTRY_MODES)
    _int(strategy["retest_minutes"], f"{where}strategy.retest_minutes", 1)
    _choice(strategy["news_guard"], f"{where}strategy.news_guard", ("off", "observe", "enforce"))
    _choice(strategy["polymarket"], f"{where}strategy.polymarket", ("off", "observe"))
    for key, w in strategy["weights"].items():
        _num(w, f"{where}strategy.weights.{key}", 0)
    if set(strategy["weights"]) != {"trend", "setup", "flow", "participation", "positioning", "context"}:
        raise ValueError(f"perps setting {where}strategy.weights needs exactly the six score components")
    if abs(sum(strategy["weights"].values()) - 100) > 1e-9:
        raise ValueError(f"perps setting {where}strategy.weights must add up to 100")

    _num(exits["breakeven_at_r"], f"{where}exits.breakeven_at_r", 0, allow_none=True, strict_lo=True)
    _num(exits["breakeven_min_atr"], f"{where}exits.breakeven_min_atr", 0)
    for key in ("breakeven_needs_swing", "be_after_partial"):
        if not isinstance(exits[key], bool):
            raise ValueError(f"perps setting {where}exits.{key} must be true or false")
    _choice(exits["trail_mode"], f"{where}exits.trail_mode", ("chandelier", "swing"))
    for key in ("trail_after_r", "trail_atr_mult", "min_trail_r"):
        _num(exits[key], f"{where}exits.{key}", 0, strict_lo=True)
    _num(exits["flip_tighten_atr"], f"{where}exits.flip_tighten_atr", 0, allow_none=True, strict_lo=True)
    _num(exits["min_trail_atr"], f"{where}exits.min_trail_atr", 0)
    _choice(exits["trail_tf"], f"{where}exits.trail_tf", ("5m", "15m", "1h", "4h"))
    partial_at = exits["partial_at"]
    if partial_at not in (None, "level"):
        _num(partial_at, f"{where}exits.partial_at", 0, strict_lo=True)
    _num(exits["partial_pct"], f"{where}exits.partial_pct", 0, 1, strict_lo=True)
    _num(exits["partial_fallback_r"], f"{where}exits.partial_fallback_r", 0, strict_lo=True)
    if exits["be_after_partial"] and partial_at is None:
        raise ValueError(f"perps setting {where}exits.be_after_partial needs exits.partial_at")
    _num(exits["max_hold_h"], f"{where}exits.max_hold_h", 0, allow_none=True, strict_lo=True)
    _num(exits["max_hold_trailing_h"], f"{where}exits.max_hold_trailing_h", 0, allow_none=True, strict_lo=True)
    _num(exits["time_stop_h"], f"{where}exits.time_stop_h", 0, allow_none=True, strict_lo=True)
    _num(exits["time_stop_min_r"], f"{where}exits.time_stop_min_r")
    _choice(exits["event_policy"], f"{where}exits.event_policy", ("protect", "flatten", "hold"))
    _int(exits["event_exit_min"], f"{where}exits.event_exit_min", 0)


def _check_flow(cfg: dict) -> None:
    """The "follow the buyers" account (flow.py)."""
    if not isinstance(cfg["enabled"], bool):
        raise ValueError("perps setting flow.enabled must be true or false")
    for key in ("starting_equity", "refill_usd", "min_trade_usd"):
        _num(cfg[key], f"flow.{key}", 0, strict_lo=True)
    _num(cfg["refill_below_usd"], "flow.refill_below_usd", 0)
    if cfg["refill_below_usd"] >= cfg["starting_equity"]:
        raise ValueError("perps setting flow.refill_below_usd must be below flow.starting_equity, or a new account "
                         "would be topped up before its first trade")
    _num(cfg["gross"], "flow.gross", 0, 5, strict_lo=True)
    for key in ("longs", "shorts"):
        _int(cfg[key], f"flow.{key}", 1, 50)
    _int(cfg["top"], "flow.top", 30, 500)
    _num(cfg["leave"], "flow.leave", 0, 0.5)
    _num(cfg["enter"], "flow.enter", 0, 0.5, strict_lo=True)
    if cfg["enter"] == 0.5 or cfg["enter"] > cfg["leave"]:
        raise ValueError("perps setting flow.leave must not be below flow.enter, which must be below 0.5: a coin "
                         "would leave the account as it enters, or stand on both sides of it")
    _num(cfg["size_range"], "flow.size_range", 1, 10)
    _num(cfg["cut_back"], "flow.cut_back", 1, 10, strict_lo=True)
    _num(cfg["short_profit"], "flow.short_profit", 0, 0.95)
    _int(cfg["short_rest_days"], "flow.short_rest_days", 0, 30)
    _int(cfg["min_age_days"], "flow.min_age_days", 30, 60)      # flow_data.py keeps no more days than that takes
    _num(cfg["min_day_usd"], "flow.min_day_usd", 0)
    _int(cfg["hour_utc"], "flow.hour_utc", 12, 23)              # Binance's files of a day are out by 11:03 UTC
    _int(cfg["stale_days"], "flow.stale_days", 2, 30)


def validate(pcfg: dict) -> None:
    """Raise ValueError naming the first bad setting. Called by perps_section_config()."""
    if not isinstance(pcfg["enabled"], bool):
        raise ValueError("perps setting enabled must be true or false")
    setup = pcfg["setup"]
    if not isinstance(setup, str) or len(setup) > 40 or not setup.isprintable() or setup != setup.strip():
        raise ValueError(f"perps setting setup must be a name of at most 40 characters on one line, got {setup!r}")
    mark = pcfg["fresh_start"]
    if mark is not None and not (isinstance(mark, str) and FRESH_MARK.fullmatch(mark)):
        raise ValueError("perps setting fresh_start must be null or a short plain word in quotes, such as \"08\" "
                         "(letters, digits, '.', '_' and '-', at most 32, the first a letter or a digit), "
                         f"got {mark!r}")
    syms = pcfg["symbols"]
    if not isinstance(syms, list) or not syms or any(s not in SYMBOLS for s in syms) or len(set(syms)) != len(syms):
        raise ValueError(f"perps.symbols must be distinct values from {SYMBOLS}")
    _choice(pcfg["decision_tf"], "decision_tf", ("1m", "5m", "15m"))
    _num(pcfg["decision_max_delay_s"], "decision_max_delay_s", 0, strict_lo=True)
    _num(pcfg["grace_s"], "grace_s", 0, 30)
    if pcfg["grace_s"] >= pcfg["decision_max_delay_s"]:
        raise ValueError("perps setting grace_s must be below decision_max_delay_s, or every decision "
                         "would arrive too late to open anything")
    _num(pcfg["post_exit_h"], "post_exit_h", 0)
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(pcfg["timezone"])
    except Exception as exc:                      # unknown key, bad type or missing tz data
        raise ValueError(f"perps.timezone {pcfg['timezone']!r} is not a known time zone") from exc
    for key in ("max_leverage", "maintenance_margin"):
        for sym in pcfg[key]:
            _choice(sym, f"{key} symbol", SYMBOLS)
    for sym in SYMBOLS:
        _num(pcfg["max_leverage"][sym], f"max_leverage.{sym}", 1, 200)
        _num(pcfg["maintenance_margin"][sym], f"maintenance_margin.{sym}", 0, 0.5, strict_lo=True)
        if pcfg["maintenance_margin"][sym] >= 1.0 / pcfg["max_leverage"][sym]:
            raise ValueError(f"perps maintenance_margin.{sym} must be below 1 / max_leverage")
    costs = pcfg["costs"]
    for key in ("taker_fee", "maker_fee"):
        _num(costs[key], f"costs.{key}", 0, 0.01)
    for key in ("entry_slippage_bps", "stop_slippage_bps"):
        _num(costs[key], f"costs.{key}", 0, 500)
    _num(costs["overshoot_frac"], "costs.overshoot_frac", 0, 1)
    _num(costs["event_slip_mult"], "costs.event_slip_mult", 1, 20)
    if not isinstance(costs["funding"], bool):
        raise ValueError("perps setting costs.funding must be true or false")
    for kind, limit in pcfg["stale_after_s"].items():
        _num(limit, f"stale_after_s.{kind}", 0, strict_lo=True)
    _subset(pcfg["sources"]["bars"], "sources.bars", BAR_VENUES, nonempty=True)
    _subset(pcfg["sources"]["liquidations"], "sources.liquidations", LIQ_VENUES)
    _num(pcfg["venue_failover_s"], "venue_failover_s", 30)
    _num(pcfg["gap_buffer_s"], "gap_buffer_s", 5, 600)
    rcfg = pcfg["regime"]
    for key in ("trend_adx", "range_adx"):
        _num(rcfg[key], f"regime.{key}", 0, 100)
    for key in ("trend_er", "chop_er", "chop_wick"):
        _num(rcfg[key], f"regime.{key}", 0, 1)
    if rcfg["range_adx"] > rcfg["trend_adx"]:
        raise ValueError("perps setting regime.range_adx must not exceed regime.trend_adx")
    if rcfg["chop_er"] >= rcfg["trend_er"]:
        raise ValueError("perps setting regime.chop_er must be below regime.trend_er, or one efficiency ratio "
                         "would read as chop and as trend at once")
    ecfg = pcfg["events"]
    for kind, window in ecfg["windows_min"].items():
        _choice(kind, "events.windows_min kind", EVENT_KINDS)
        if not (isinstance(window, list) and len(window) == 2):
            raise ValueError(f"perps setting events.windows_min.{kind} must be [before, after] minutes")
        for m in window:
            _num(m, f"events.windows_min.{kind}", 0, 600)
    if set(ecfg["windows_min"]) != set(EVENT_KINDS):
        raise ValueError(f"perps setting events.windows_min must list every kind {list(EVENT_KINDS)}")
    windows = ecfg["fixed_windows_et"]
    if not isinstance(windows, list) or not windows:
        # The fail-closed fallback when no calendar is known (spec 6.5): an empty list would switch it off.
        raise ValueError("perps setting events.fixed_windows_et must be a non-empty list of [\"HH:MM\", \"HH:MM\"] "
                         "pairs: they block entries around US releases when no calendar is known")
    for window in windows:
        if not (isinstance(window, list) and len(window) == 2 and _clock(window[0]) and _clock(window[1], end=True)):
            raise ValueError(f"perps setting events.fixed_windows_et must hold [\"HH:MM\", \"HH:MM\"] pairs "
                             f"(00:00 to 23:59; an end may be 24:00), got {window!r}")
        if window[0] >= window[1]:
            raise ValueError(f"perps setting events.fixed_windows_et window {window!r} must start before it ends")
    vb = pcfg["volume_baseline"]
    for key in ("weekday_samples", "weekend_samples", "min_samples"):
        _int(vb[key], f"volume_baseline.{key}", 1, 60)
    if vb["min_samples"] > min(vb["weekday_samples"], vb["weekend_samples"]):
        raise ValueError("perps setting volume_baseline.min_samples must not exceed the samples kept")
    if vb["tz"] is not None:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(vb["tz"])
        except Exception as exc:
            raise ValueError(f"perps volume_baseline.tz {vb['tz']!r} is not a known time zone") from exc
    _int(pcfg["backtest"]["warmup_days"], "backtest.warmup_days", 1, 400)
    _num(pcfg["backtest"]["min_mem_gib"], "backtest.min_mem_gib", 0)
    for key, days in pcfg["retention_days"].items():
        _int(days, f"retention_days.{key}", 1)
    report = pcfg["report"]
    if not isinstance(report["chart"], bool):
        raise ValueError("perps setting report.chart must be true or false")
    _choice(report["chart_tf"], "report.chart_tf", ("5m", "15m", "1h"))
    _num(report["chart_hours"], "report.chart_hours", 1, 168)
    for key in ("mover_h1_pct", "mover_h24_pct"):
        _num(report[key], f"report.{key}", 0, strict_lo=True)
    watch = report["meme_watchlist"]
    if not isinstance(watch, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not v
                                          for k, v in watch.items()):
        raise ValueError("perps report.meme_watchlist must map symbol -> mint")
    if not pcfg["variants"]:
        raise ValueError("perps.variants needs at least one book")
    if "base" not in pcfg["variants"]:
        raise ValueError("perps.variants must keep the base book (every other book is compared with it)")
    if pcfg["open_books"] is not None:
        _subset(pcfg["open_books"], "open_books", pcfg["variants"])
    _check_guides(pcfg["guides"], pcfg["variants"])
    _check_flow(pcfg["flow"])
    alerts = pcfg["alerts"]
    if not isinstance(alerts["enabled"], bool):
        raise ValueError("perps setting alerts.enabled must be true or false")
    if not isinstance(alerts["explain"], bool):
        raise ValueError("perps setting alerts.explain must be true or false")
    _num(alerts["poll_s"], "alerts.poll_s", 30)
    for key in ("meme_h1_pct", "meme_h24_pct", "perps_h1_pct", "meme_perp_h1_pct", "cooldown_h"):
        _num(alerts[key], f"alerts.{key}", 0, strict_lo=True)
    _int(alerts["max_per_hour"], "alerts.max_per_hour", 1)
    books = alerts["trade_books"]
    if not isinstance(books, list) or any(not isinstance(b, str) or b not in pcfg["variants"] for b in books):
        raise ValueError("perps alerts.trade_books must list books from perps.variants")
    news = pcfg["news"]
    _url(news["calendar_url"], "news.calendar_url")
    _num(news["calendar_poll_s"], "news.calendar_poll_s", 300)
    if not isinstance(news["rss"], list) or len(news["rss"]) > 20:
        raise ValueError("perps setting news.rss must be a list of at most 20 feed URLs")
    for url in news["rss"]:
        _url(url, "news.rss")
    _num(news["rss_poll_s"], "news.rss_poll_s", 30)
    _int(news["max_items"], "news.max_items", 10, 10000)
    pm = pcfg["polymarket"]
    _url(pm["url"], "polymarket.url")
    _num(pm["poll_s"], "polymarket.poll_s", 30)
    _int(pm["keep_per_group"], "polymarket.keep_per_group", 1, 50)
    groups = pm["groups"]
    if not isinstance(groups, dict) or not groups or any(
            not isinstance(g, str) or not g or not isinstance(words, list) or not words
            or any(not isinstance(w, str) or not w.strip() for w in words) for g, words in groups.items()):
        raise ValueError("perps setting polymarket.groups must map group names to non-empty keyword lists")
    _check_sections(pcfg["risk"], pcfg["strategy"], pcfg["exits"], pcfg, "")
    for name, over in pcfg["variants"].items():
        if not isinstance(name, str) or not name.replace("_", "").isalnum():
            raise ValueError(f"perps variant name {name!r} must be letters, digits or underscores")
        if over is not None and not isinstance(over, dict):
            raise ValueError(f"perps variant {name} must be a mapping of sections, or false to remove it")
        unknown = set(over or {}) - set(_SECTIONS)
        if unknown:
            raise ValueError(f"perps variant {name} has unknown sections {sorted(unknown)}")
        for section, sec_over in (over or {}).items():
            if sec_over is not None and not isinstance(sec_over, dict):     # null keeps the registered overrides
                raise ValueError(f"perps setting variants.{name}.{section} must be a mapping, got {sec_over!r}")
        for key in ((over or {}).get("strategy") or {}):
            if key not in PASS_KEYS:
                raise ValueError(f"perps variants.{name}.strategy.{key} changes the shared signal: "
                                 f"set it in the base strategy")
        v = variant_config(pcfg, name)
        _check_sections(v["risk"], v["strategy"], v["exits"], pcfg, f"variants.{name}.")
