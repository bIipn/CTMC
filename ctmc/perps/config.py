"""Settings for the perps paper desk: defaults, variant books and validation.

config.yaml may hold a `perps:` section; it is laid over PERPS_DEFAULTS key by key (lists and
plain values replace). Each variant ("book") is the base `risk`, `strategy` and `exits`
sections with that variant's overrides laid on top. Every variant trades the same signals in
its own simulated account, so the books compare like for like.
"""
from __future__ import annotations

import copy
import math

from ctmc.perps.models import SYMBOLS, TIMEFRAMES

PERPS_DEFAULTS: dict = {
    "enabled": True,
    "symbols": list(SYMBOLS),
    "timezone": "America/Los_Angeles",        # days, reports and the time-of-day study use Pacific time
    "night_window_pt": [0, 4],                  # the owner's old trading hours, kept as a comparison
    "decision_tf": "5m",                        # setups are checked when a bar of this timeframe closes
    "baseline_days": 14,                        # volume is compared with the same Pacific time of day
    "sources": {                                # tried in order for each kind of data
        "candles": ["binance", "hyperliquid"],  # Binance first: its candles carry taker-buy volume
        "trades": ["hyperliquid", "binance"],
        "ctx": ["hyperliquid", "binance"],
        "book": ["hyperliquid", "binance"],
        "liquidations": ["binance", "bybit", "okx"],
    },
    "blocked_retry_hours": 6,                   # a source refused for the region is retried this late
    "stale_after_s": {"trades": 30, "ctx": 60, "book": 45, "bar_1m": 150,
                      "liquidations": 900, "calendar": 86400, "headlines": 1800, "polymarket": 900},
    "max_leverage": {"BTC": 40, "ETH": 25, "SOL": 20},          # venue ceilings (Hyperliquid)
    "maintenance_margin": {"BTC": 0.0125, "ETH": 0.02, "SOL": 0.025},
    "costs": {
        "taker_fee": 0.00045,                   # Hyperliquid base tier; Binance taker is 0.0005
        "maker_fee": 0.00015,
        "entry_slippage_bps": 2.0,              # on top of half the spread when the book is known
        "stop_slippage_bps": 5.0,               # stops fill worse than entries
        "funding": True,
    },
    "risk": {
        "starting_equity": 1000.0,              # simulated USD per book
        "margin_usd": 100.0,                    # isolated margin per trade
        "leverage": 10,                         # $100 at 10x = $1,000 of exposure
        "leverage_by_score": [],                # [[min score, leverage, max loss usd], ...] (ascending)
        "size_mode": "fixed",                   # fixed: skip if the planned loss is over the cap
                                                # fit: shrink the exposure to fit the cap (min_notional floor)
        "min_notional_usd": 500.0,
        "max_loss_usd": 10.0,                   # planned loss per trade, fees and slippage included
        "min_stop_pct": 0.0025,                 # tighter stops are noise
        "liq_buffer": 2.0,                      # the stop must sit at most half way to liquidation
        "max_open_positions": 3,
        "max_same_direction": 2,                # BTC, ETH and SOL move together
        "daily_loss_usd": 30.0,                 # no new entries for the rest of the Pacific day
        "cooldown_after_loss_min": 30,          # same symbol and side
        "losing_streak_pause": [3, 120],        # after 3 losses in a row, pause 120 minutes
    },
    "strategy": {
        "min_score": 60,
        "bias_min": 0.25,                       # higher-timeframe agreement needed to trade that side
        "trend_weights": {"1M": 0.5, "1w": 1, "1d": 2, "4h": 2, "1h": 3},
        "ema_fast": 20,
        "ema_slow": 50,
        "breakout_lookback": 12,                # decision-timeframe bars (12 x 5m = the last hour)
        "max_extension_atr": 2.5,               # blocked when this far from VWAP (ATR of 15m)
        "min_rr": 2.0,                          # room to the next level, in multiples of the stop distance
        "require_flow": False,
        "min_volume_z": None,                   # None = scored, not required
        "funding_crowded_8h": 0.0005,           # 0.05% per 8h against the trade counts as crowded
        "event_blackout_min": [30, 15],         # minutes before and after a high-impact USD release
        "hours_pt": None,                       # [start, end) Pacific hours, None = around the clock
        "news_guard": "observe",                # off | observe | enforce
        "polymarket": "observe",                # off | observe
        "chop_blocks": True,
        "weights": {"trend": 30, "setup": 25, "flow": 15, "participation": 10,
                    "positioning": 10, "context": 10},
    },
    "exits": {
        "breakeven_at_r": 1.0,                  # move the stop to entry plus costs at +1R
        "trail_after_r": 1.0,
        "trail_atr_mult": 3.0,                  # chandelier distance; never tighter than min_trail_r
        "trail_tf": "15m",
        "min_trail_r": 0.75,
        "partial_at_r": None,                   # e.g. 2.0 takes partial_pct off at +2R
        "partial_pct": 0.3,
        "time_stop_h": 4,                       # close if it has not reached time_stop_min_r by then
        "time_stop_min_r": 0.5,
        "max_hold_h": 12,
        "flip_tighten_atr": 1.0,
    },
    "variants": {
        "base": {},
        "strict": {"strategy": {"min_score": 75, "require_flow": True, "min_volume_z": 0.5}},
        "conviction": {"risk": {"leverage_by_score": [[60, 5, 5.0], [72, 10, 10.0], [84, 20, 20.0]]}},
        "runner": {"exits": {"trail_atr_mult": 4.0, "breakeven_at_r": 1.5, "trail_after_r": 1.5,
                             "time_stop_h": None, "max_hold_h": 24}},
        "night": {"strategy": {"hours_pt": [0, 4]}},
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
    },
    "news": {
        "calendar_url": "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        "calendar_poll_s": 21600,
        "rss": ["https://www.coindesk.com/arc/outboundfeeds/rss/",
                "https://cointelegraph.com/rss",
                "https://decrypt.co/feed"],
        "rss_poll_s": 180,
        "max_items": 400,
    },
    "polymarket": {
        "url": "https://gamma-api.polymarket.com/markets",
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


def perps_config(cfg: dict | None) -> dict:
    """The validated perps settings from a loaded config (the whole config or its perps section)."""
    section = (cfg or {}).get("perps", cfg if cfg and "variants" in cfg else None)
    out = merge(PERPS_DEFAULTS, section or {})
    validate(out)
    return out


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


def _num(value, name: str, lo: float | None = None, hi: float | None = None, allow_none: bool = False,
         strict_lo: bool = False) -> None:
    if value is None and allow_none:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"perps setting {name} must be a finite number, got {value!r}")
    if lo is not None and (value < lo or (strict_lo and value == lo)):
        raise ValueError(f"perps setting {name} must be {'>' if strict_lo else '>='} {lo}, got {value!r}")
    if hi is not None and value > hi:
        raise ValueError(f"perps setting {name} must be <= {hi}, got {value!r}")


def _check_sections(risk: dict, strategy: dict, exits: dict, pcfg: dict, where: str) -> None:
    _num(risk["starting_equity"], f"{where}risk.starting_equity", 0, strict_lo=True)
    _num(risk["margin_usd"], f"{where}risk.margin_usd", 0, strict_lo=True)
    _num(risk["leverage"], f"{where}risk.leverage", 1, max(pcfg["max_leverage"].values()))
    _num(risk["max_loss_usd"], f"{where}risk.max_loss_usd", 0, strict_lo=True)
    _num(risk["min_notional_usd"], f"{where}risk.min_notional_usd", 0)
    _num(risk["min_stop_pct"], f"{where}risk.min_stop_pct", 0, 0.5)
    _num(risk["liq_buffer"], f"{where}risk.liq_buffer", 1)
    _num(risk["max_open_positions"], f"{where}risk.max_open_positions", 1)
    _num(risk["max_same_direction"], f"{where}risk.max_same_direction", 1)
    _num(risk["daily_loss_usd"], f"{where}risk.daily_loss_usd", 0, strict_lo=True)
    _num(risk["cooldown_after_loss_min"], f"{where}risk.cooldown_after_loss_min", 0)
    if risk["size_mode"] not in ("fixed", "fit"):
        raise ValueError(f"perps setting {where}risk.size_mode must be fixed or fit")
    streak = risk["losing_streak_pause"]
    if not (isinstance(streak, list) and len(streak) == 2):
        raise ValueError(f"perps setting {where}risk.losing_streak_pause must be [losses, minutes]")
    _num(streak[0], f"{where}risk.losing_streak_pause[0]", 1)
    _num(streak[1], f"{where}risk.losing_streak_pause[1]", 0)
    last = -math.inf
    for band in risk["leverage_by_score"]:
        if not (isinstance(band, list) and len(band) == 3):
            raise ValueError(f"perps setting {where}risk.leverage_by_score needs [min score, leverage, max loss] rows")
        _num(band[0], f"{where}risk.leverage_by_score score", 0, 100)
        _num(band[1], f"{where}risk.leverage_by_score leverage", 1, max(pcfg["max_leverage"].values()))
        _num(band[2], f"{where}risk.leverage_by_score max loss", 0, strict_lo=True)
        if band[0] <= last:
            raise ValueError(f"perps setting {where}risk.leverage_by_score must ascend by score")
        last = band[0]
    _num(strategy["min_score"], f"{where}strategy.min_score", 0, 100)
    _num(strategy["bias_min"], f"{where}strategy.bias_min", 0, 1)
    _num(strategy["min_rr"], f"{where}strategy.min_rr", 0)
    _num(strategy["max_extension_atr"], f"{where}strategy.max_extension_atr", 0, strict_lo=True)
    _num(strategy["min_volume_z"], f"{where}strategy.min_volume_z", allow_none=True)
    _num(strategy["funding_crowded_8h"], f"{where}strategy.funding_crowded_8h", 0)
    _num(strategy["breakout_lookback"], f"{where}strategy.breakout_lookback", 2)
    if strategy["news_guard"] not in ("off", "observe", "enforce"):
        raise ValueError(f"perps setting {where}strategy.news_guard must be off, observe or enforce")
    if strategy["polymarket"] not in ("off", "observe"):
        raise ValueError(f"perps setting {where}strategy.polymarket must be off or observe")
    hours = strategy["hours_pt"]
    if hours is not None:
        if not (isinstance(hours, list) and len(hours) == 2):
            raise ValueError(f"perps setting {where}strategy.hours_pt must be [start, end) or null")
        for h in hours:
            _num(h, f"{where}strategy.hours_pt", 0, 24)
    for tf in strategy["trend_weights"]:
        if tf not in TIMEFRAMES:
            raise ValueError(f"perps setting {where}strategy.trend_weights has unknown timeframe {tf!r}")
    for key, w in strategy["weights"].items():
        _num(w, f"{where}strategy.weights.{key}", 0)
    if set(strategy["weights"]) != {"trend", "setup", "flow", "participation", "positioning", "context"}:
        raise ValueError(f"perps setting {where}strategy.weights needs exactly the six score components")
    if abs(sum(strategy["weights"].values()) - 100) > 1e-9:
        raise ValueError(f"perps setting {where}strategy.weights must add up to 100")
    for key in ("breakeven_at_r", "trail_after_r", "trail_atr_mult", "min_trail_r", "flip_tighten_atr"):
        _num(exits[key], f"{where}exits.{key}", 0, strict_lo=True)
    _num(exits["partial_at_r"], f"{where}exits.partial_at_r", 0, allow_none=True, strict_lo=True)
    _num(exits["partial_pct"], f"{where}exits.partial_pct", 0, 1, strict_lo=True)
    _num(exits["time_stop_h"], f"{where}exits.time_stop_h", 0, allow_none=True, strict_lo=True)
    _num(exits["time_stop_min_r"], f"{where}exits.time_stop_min_r", 0)
    _num(exits["max_hold_h"], f"{where}exits.max_hold_h", 0, allow_none=True, strict_lo=True)
    if exits["trail_tf"] not in TIMEFRAMES:
        raise ValueError(f"perps setting {where}exits.trail_tf has unknown timeframe")


def validate(pcfg: dict) -> None:
    """Raise ValueError naming the first bad setting. Called by perps_config()."""
    syms = pcfg["symbols"]
    if not syms or any(s not in SYMBOLS for s in syms) or len(set(syms)) != len(syms):
        raise ValueError(f"perps.symbols must be distinct values from {SYMBOLS}")
    if pcfg["decision_tf"] not in ("1m", "5m", "15m"):
        raise ValueError("perps.decision_tf must be 1m, 5m or 15m")
    _num(pcfg["baseline_days"], "baseline_days", 1, 60)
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
    for kind, limit in pcfg["stale_after_s"].items():
        _num(limit, f"stale_after_s.{kind}", 0, strict_lo=True)
    for kind, names in pcfg["sources"].items():
        if not isinstance(names, list):
            raise ValueError(f"perps.sources.{kind} must be a list")
    if not pcfg["variants"]:
        raise ValueError("perps.variants needs at least one book")
    alerts = pcfg["alerts"]
    _num(alerts["poll_s"], "alerts.poll_s", 30)
    for key in ("meme_h1_pct", "meme_h24_pct", "perps_h1_pct", "cooldown_h"):
        _num(alerts[key], f"alerts.{key}", 0, strict_lo=True)
    _num(alerts["max_per_hour"], "alerts.max_per_hour", 1)
    if not isinstance(alerts["trade_books"], list) or any(b not in pcfg["variants"] for b in alerts["trade_books"]):
        raise ValueError("perps alerts.trade_books must list books from perps.variants")
    watch = pcfg["report"]["meme_watchlist"]
    if not isinstance(watch, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not v
                                          for k, v in watch.items()):
        raise ValueError("perps report.meme_watchlist must map symbol -> mint")
    _check_sections(pcfg["risk"], pcfg["strategy"], pcfg["exits"], pcfg, "")
    for name, over in pcfg["variants"].items():
        if not isinstance(name, str) or not name.replace("_", "").isalnum():
            raise ValueError(f"perps variant name {name!r} must be letters, digits or underscores")
        unknown = set(over or {}) - set(_SECTIONS)
        if unknown:
            raise ValueError(f"perps variant {name} has unknown sections {sorted(unknown)}")
        v = variant_config(pcfg, name)
        _check_sections(v["risk"], v["strategy"], v["exits"], pcfg, f"variants.{name}.")
