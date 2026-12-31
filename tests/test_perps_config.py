"""config.py: perps defaults, books and validation (docs/PERPS_SPEC.md section 4).

These tests pin what it promises: every bad setting is refused with a ValueError naming it. Every
config is built inline; config.yaml is only read, never written.
"""
from __future__ import annotations

import copy
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from ctmc.perps.config import (FREE_MAPS, PASS_KEYS, PERPS_DEFAULTS, cost_floor, cost_frac, merge,
                               perps_config, perps_section_config, validate, variant_config, variants)
from ctmc.perps.models import TF_SECONDS

ROOT = Path(__file__).parents[1]
COSTS = PERPS_DEFAULTS["costs"]
# The registered books in order (spec section 4 table); section 7 fixes the list in advance.
BOOKS = ("base", "loose", "score70", "score80", "confirm", "stop5m", "retest", "no_be", "quick", "ride",
         "fixed10", "conviction", "scale", "flat_events", "night", "swing", "swing1h")
SECTIONS = ("risk", "strategy", "exits")


def nest(path: tuple, value) -> dict:
    """{"a": {"b": value}} for the path ("a", "b")."""
    out = value
    for key in reversed(path):
        out = {key: out}
    return out


def dig(cfg: dict, path: tuple):
    for key in path:
        cfg = cfg[key]
    return cfg


def without(d: dict, key) -> dict:
    return {k: v for k, v in d.items() if k != key}


def rejected(section, *words: str) -> str:
    """The ValueError message for a section that must not load; each word must appear in it."""
    with pytest.raises(ValueError) as info:
        perps_section_config(section)
    message = str(info.value)
    for word in words:
        assert word in message, message
    return message


# --- defaults -------------------------------------------------------------------------------------

def test_defaults_load_and_validate():
    pcfg = perps_section_config(None)
    assert pcfg == PERPS_DEFAULTS
    assert pcfg["enabled"] is True
    assert tuple(pcfg["variants"]) == BOOKS
    validate(copy.deepcopy(pcfg))                   # a loaded config validates again unchanged
    validate(copy.deepcopy(PERPS_DEFAULTS))


def test_loaded_settings_never_share_objects_with_the_defaults_or_the_input():
    section = {"strategy": {"kinds": ["breakout"]}, "risk": {"leverage_ladder": [10, 5]}}
    section_before = copy.deepcopy(section)
    defaults_before = copy.deepcopy(PERPS_DEFAULTS)
    pcfg = perps_section_config(section)
    pcfg["strategy"]["kinds"].append("reclaim")
    pcfg["risk"]["leverage_ladder"].append(2)
    pcfg["strategy"]["trend_weights"]["1w"] = 99
    pcfg["variants"]["loose"]["strategy"]["kinds"].append("chase")
    pcfg["report"]["meme_watchlist"]["COIN_A"] = "MINT_A"
    assert section == section_before
    assert PERPS_DEFAULTS == defaults_before
    assert perps_section_config(None) == defaults_before


def test_default_timezone_is_pacific_through_zoneinfo_with_its_dst_days():
    """Rule 10: local days come from America/Los_Angeles, never a fixed offset (23- and 25-hour days)."""
    assert PERPS_DEFAULTS["timezone"] == "America/Los_Angeles"
    tz = ZoneInfo(PERPS_DEFAULTS["timezone"])

    def hours(day: date) -> float:
        start = datetime.combine(day, datetime.min.time(), tzinfo=tz)
        end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=tz)
        return (end.timestamp() - start.timestamp()) / 3600

    assert [hours(d) for d in (date(2025, 3, 9), date(2025, 11, 2), date(2026, 3, 8), date(2026, 11, 1))] \
        == [23, 25, 23, 25]
    assert hours(date(2025, 6, 15)) == 24


# --- perps_config and perps_section_config ----------------------------------------------------------

def test_perps_config_reads_the_perps_section_of_a_loaded_file():
    defaults = perps_section_config(None)
    assert perps_config(None) == defaults
    assert perps_config({}) == defaults
    assert perps_config({"mode": "paper"}) == defaults            # a missing section means all defaults
    assert perps_config({"perps": None}) == defaults
    assert perps_config({"perps": {"risk": {"margin_usd": 50.0}}})["risk"]["margin_usd"] == 50.0
    assert perps_config({"perps": False})["enabled"] is False


def test_false_switches_the_desk_off_and_keeps_every_other_default():
    pcfg = perps_section_config(False)
    assert pcfg["enabled"] is False
    assert without(pcfg, "enabled") == without(PERPS_DEFAULTS, "enabled")


@pytest.mark.parametrize("section", [None, True, {}], ids=["null", "true", "empty"])
def test_null_true_and_an_empty_section_mean_the_defaults(section):
    assert perps_section_config(section) == PERPS_DEFAULTS


@pytest.mark.parametrize("section", [0, 1, 1.5, "", "false", "off", [], ["risk"], ("enabled",)], ids=repr)
def test_any_other_non_mapping_is_an_error(section):
    """Only the booleans count: YAML 0 or "false" is a mistake, not a switch."""
    rejected(section, "perps section must be a mapping, true, false or empty", type(section).__name__)


def test_yaml_spellings_of_the_section():
    defaults = perps_section_config(None)
    assert perps_config(yaml.safe_load("perps:\n")) == defaults
    assert perps_config(yaml.safe_load("perps: true\n")) == defaults
    assert perps_config(yaml.safe_load("perps: false\n"))["enabled"] is False
    pcfg = perps_config(yaml.safe_load("perps:\n  variants:\n    night: false\n"))
    assert "night" not in pcfg["variants"]


def test_a_mapping_is_laid_over_the_defaults_key_by_key():
    pcfg = perps_section_config({"risk": {"margin_usd": 50.0},
                                 "strategy": {"kinds": ["breakout"]},
                                 "stale_after_s": {"ctx": 90},
                                 "exits": {"max_hold_h": None},
                                 "report": {"meme_watchlist": None},
                                 "regime": None})
    assert pcfg["risk"]["margin_usd"] == 50.0
    assert without(pcfg["risk"], "margin_usd") == without(PERPS_DEFAULTS["risk"], "margin_usd")
    assert pcfg["strategy"]["kinds"] == ["breakout"]                                 # lists replace
    assert pcfg["stale_after_s"] == {**PERPS_DEFAULTS["stale_after_s"], "ctx": 90}   # maps merge
    assert pcfg["exits"]["max_hold_h"] is None                                       # null replaces a value
    assert pcfg["report"]["meme_watchlist"] == {}                                    # null keeps a section
    assert pcfg["regime"] == PERPS_DEFAULTS["regime"]


def test_merge_replaces_lists_and_values_merges_maps_and_copies():
    base = {"a": {"x": 1, "y": [1, 2]}, "b": 2, "c": {"z": 3}}
    over = {"a": {"y": [9]}, "b": None, "c": None, "d": {"new": [1]}}
    out = merge(base, over)
    assert out == {"a": {"x": 1, "y": [9]}, "b": None, "c": {"z": 3}, "d": {"new": [1]}}
    out["a"]["y"].append(10)
    out["d"]["new"].append(2)
    out["c"]["z"] = 4
    assert base == {"a": {"x": 1, "y": [1, 2]}, "b": 2, "c": {"z": 3}}
    assert over == {"a": {"y": [9]}, "b": None, "c": None, "d": {"new": [1]}}
    assert merge(base, None) == base
    assert merge(base, None) is not base


# --- unknown names ----------------------------------------------------------------------------------

@pytest.mark.parametrize("section, setting", [
    pytest.param(s, name, id=name) for s, name in [
        ({"enabeld": True}, "enabeld"),
        ({"strategy": {"min_scor": 60}}, "strategy.min_scor"),
        ({"risk": {"max_loss": 10.0}}, "risk.max_loss"),
        ({"exits": {"breakeven_at": 1.0}}, "exits.breakeven_at"),
        ({"stale_after_s": {"trade": 30}}, "stale_after_s.trade"),
        ({"costs": {"taker": 0.001}}, "costs.taker"),
        ({"sources": {"bar": ["binance"]}}, "sources.bar"),
        ({"regime": {"trend_adxx": 20}}, "regime.trend_adxx"),
        ({"events": {"window_min": {}}}, "events.window_min"),
        ({"volume_baseline": {"timezone": "UTC"}}, "volume_baseline.timezone"),
        ({"backtest": {"warmup": 30}}, "backtest.warmup"),
        ({"retention_days": {"bars_5m": 30}}, "retention_days.bars_5m"),
        ({"report": {"charts": True}}, "report.charts"),
        ({"alerts": {"poll": 60}}, "alerts.poll"),
        ({"news": {"rss_poll": 60}}, "news.rss_poll"),
        ({"polymarket": {"group": {}}}, "polymarket.group"),
        ({"strategy": {1: 2}}, "strategy.1"),
    ]
])
def test_unknown_setting_names_are_rejected(section, setting):
    rejected(section, f"perps setting {setting} is unknown")


def test_stale_after_s_lists_only_the_limits_something_reads():
    """Liquidation freshness comes from how long each source has been connected (liq_since), never
    from an age limit, so a liquidations limit would be a setting that changes nothing."""
    assert set(PERPS_DEFAULTS["stale_after_s"]) == {"trades", "ctx", "book", "bar_1m", "calendar",
                                                    "headlines", "polymarket"}
    rejected({"stale_after_s": {"liquidations": 900}}, "perps setting stale_after_s.liquidations is unknown")


def test_blocked_retry_hours_is_gone_and_refused():
    """A source refused for the region stays off until restart (6.14), so no retry setting is read; a
    config.yaml that still sets one is refused rather than silently ignored."""
    assert "blocked_retry_hours" not in PERPS_DEFAULTS
    rejected({"blocked_retry_hours": 6}, "perps setting blocked_retry_hours is unknown")


@pytest.mark.parametrize("section, setting", [
    ({"variants": {"no_be": {"exits": {"breakeven_at": None}}}}, "exits.breakeven_at"),
    ({"variants": {"quick": {"exits": {"max_hold_trail_h": 4}}}}, "exits.max_hold_trail_h"),
    ({"variants": {"fixed10": {"risk": {"levrage": 5}}}}, "risk.levrage"),
], ids=["no_be.exits", "quick.exits", "fixed10.risk"])
def test_unknown_setting_names_inside_a_book_are_rejected(section, setting):
    """The message names the book, as the path is written in config.yaml."""
    [book] = section["variants"]
    rejected(section, f"perps setting variants.{book}.{setting} is unknown")


def test_an_unknown_section_inside_a_book_is_rejected():
    rejected({"variants": {"base": {"exit": {"max_hold_h": 2}}}}, "perps variant base has unknown section 'exit'")


@pytest.mark.parametrize("section, words", [
    ({"risk": 5}, "perps setting risk must be a mapping"),
    ({"stale_after_s": [30]}, "perps setting stale_after_s must be a mapping"),
    ({"strategy": {"weights": 100}}, "perps setting strategy.weights must be a mapping"),
    ({"report": {"meme_watchlist": ["COIN_A"]}}, "perps setting report.meme_watchlist must be a mapping"),
    ({"variants": ["base"]}, "perps setting variants must map book names to overrides"),
], ids=["risk", "stale_after_s", "weights", "meme_watchlist", "variants"])
def test_a_section_given_as_a_plain_value_is_rejected(section, words):
    rejected(section, words)


# --- maps keyed by data (FREE_MAPS) -------------------------------------------------------------------

@pytest.mark.parametrize("path, key, value", [
    (("strategy", "trend_weights"), "30m", 1),
    (("strategy", "trend_ema"), "1d", [10, 30]),
    (("report", "meme_watchlist"), "COIN_A", "MINT_A"),
    (("polymarket", "groups"), "xrp", ["ripple", "xrp "]),
], ids=["trend_weights", "trend_ema", "meme_watchlist", "polymarket.groups"])
def test_free_map_keys_accept_new_keys(path, key, value):
    assert path in FREE_MAPS
    got = dig(perps_section_config(nest(path + (key,), value)), path)
    assert got[key] == value
    assert without(got, key) == dig(PERPS_DEFAULTS, path)          # the default keys stay


@pytest.mark.parametrize("section, words", [
    ({"strategy": {"trend_weights": {"2h": 1}}}, "strategy.trend_weights timeframe must be one of"),
    ({"strategy": {"trend_ema": {"2h": [5, 10]}}}, "strategy.trend_ema timeframe must be one of"),
    ({"strategy": {"allowed_regimes": {"scalp": ["trend"]}}}, "strategy.allowed_regimes must list every kind"),
    ({"strategy": {"weights": {"luck": 0}}}, "strategy.weights needs exactly the six score components"),
    ({"events": {"windows_min": {"GDP": [15, 15]}}}, "events.windows_min kind must be one of"),
], ids=["timeframes", "trend_ema", "setup-kinds", "score-components", "event-kinds"])
def test_free_map_keys_are_checked_where_a_fixed_list_exists(section, words):
    rejected(section, words)


@pytest.mark.parametrize("section, words", [
    ({"report": {"meme_watchlist": {1: "MINT_A"}}}, "perps setting report.meme_watchlist keys must be strings"),
    ({"polymarket": {"groups": {7: ["seven"]}}}, "perps setting polymarket.groups keys must be strings"),
    ({"max_leverage": {None: 10}}, "perps setting max_leverage keys must be strings"),
], ids=["meme_watchlist", "polymarket.groups", "max_leverage"])
def test_free_map_keys_must_be_strings(section, words):
    rejected(section, words)


@pytest.mark.parametrize("path, value", [
    (("max_leverage", "SOL"), 10),
    (("maintenance_margin", "ETH"), 0.01),
    (("strategy", "tick", "BTC"), 0.5),
    (("strategy", "liq_climax_floor_usd", "SOL"), 300_000.0),
], ids=["max_leverage", "maintenance_margin", "tick", "liq_climax_floor_usd"])
def test_symbol_keyed_maps_take_known_symbols(path, value):
    assert dig(perps_section_config(nest(path, value)), path) == value


@pytest.mark.parametrize("path, value", [
    pytest.param(("max_leverage", "SOLL"), 10, id="max_leverage"),
    pytest.param(("maintenance_margin", "SOLL"), 0.01, id="maintenance_margin"),
    pytest.param(("strategy", "tick", "SOLL"), 0.01, id="tick"),
    pytest.param(("strategy", "liq_climax_floor_usd", "SOLL"), 300_000.0, id="liq_climax_floor_usd"),
])
def test_symbol_keyed_maps_reject_unknown_symbols(path, value):
    """Data keys are checked where a fixed list exists (spec section 4): a typo such as SOLL must not load
    and leave the setting the owner meant unapplied."""
    rejected(nest(path, value), "perps setting " + ".".join(path[:-1]) + " symbol must be one of", "'SOLL'")


@pytest.mark.parametrize("symbol", ["sol", "BTC ", "XYZ", ""], ids=repr)
def test_symbol_keys_must_be_spelled_exactly(symbol):
    rejected({"max_leverage": {symbol: 10}}, "max_leverage symbol must be one of")


def test_a_stray_max_leverage_key_cannot_lift_the_leverage_cap():
    rejected({"risk": {"leverage": 150, "leverage_ladder": [150, 100]}}, "risk.leverage")   # the cap holds
    rejected({"max_leverage": {"XYZ": 200}, "risk": {"leverage": 150, "leverage_ladder": [150, 100]}},
             "max_leverage symbol", "'XYZ'")


def test_the_leverage_cap_is_the_highest_symbol_cap():
    pcfg = perps_section_config({"max_leverage": {"BTC": 50, "SOL": 10}, "risk": {"leverage": 50}})
    assert pcfg["risk"]["leverage"] == 50
    rejected({"max_leverage": {"BTC": 30}, "risk": {"leverage": 35}}, "perps setting risk.leverage must be <= 30")


@pytest.mark.parametrize("path", [("strategy", "tick", "BTC"), ("strategy", "liq_climax_floor_usd", "ETH")],
                         ids=["tick", "liq_climax_floor_usd"])
@pytest.mark.parametrize("bad", [None, 0, -1.0, "1"], ids=repr)
def test_every_configured_symbol_needs_a_positive_tick_and_liquidation_floor(path, bad):
    rejected(nest(path, bad), ".".join(path))


# --- books ------------------------------------------------------------------------------------------

def test_registered_books_match_the_spec_table():
    assert tuple(PERPS_DEFAULTS["variants"]) == BOOKS
    assert len(BOOKS) == 17                         # a typo cannot add an eighteenth book
    assert PERPS_DEFAULTS["variants"]["base"] == {}


def changes(pcfg: dict, name: str) -> dict:
    """{(section, key): value} for every setting where book `name` differs from base."""
    base, book = variant_config(pcfg, "base"), variant_config(pcfg, name)
    return {(s, k): book[s][k] for s in SECTIONS for k in book[s] if book[s][k] != base[s][k]}


# The long-hold book (spec section 4): its own slow strategy, not a variant of base. Every setting its rules
# rest on is pinned, so retuning base never changes it. The rules come from research/long_hold.py.
SWING = {
    "strategy": {"kinds": ["swing"], "stop_basis": "4h", "min_score": 0, "min_rr": 0,
                 "ignore_blockers": ["bias", "leader", "structure", "daily", "regime", "extension", "chase",
                                     "funding"],
                 "require_confirm": False, "min_volume_z": None, "hours_pt": None, "entry_mode": "market"},
    "risk": {"size_mode": "fit_leverage", "margin_usd": 100.0,
             "leverage_ladder": [10, 8, 6, 5, 4, 3, 2.5, 2, 1.5, 1.2, 1], "max_loss_usd": 20.0, "risk_by_score": [],
             "min_notional_usd": 100.0, "liq_buffer": 2.0, "max_open_positions": 8, "max_same_direction": 8,
             "cluster_risk_usd": 200.0, "daily_loss_usd": 400.0, "cooldown_after_loss_min": 0, "reentry_max": 0,
             "losing_streak_pause": [3, 0]},
    "exits": {"breakeven_at_r": None, "trail_mode": "chandelier", "trail_after_r": 0.1, "trail_atr_mult": 10.0,
              "trail_tf": "4h", "min_trail_atr": 0.0, "min_trail_r": 1.0, "flip_tighten_atr": None,
              "partial_at": None, "max_hold_h": None, "max_hold_trailing_h": None, "time_stop_h": None,
              "event_policy": "hold"},
}
# The same rule on 1h bars: the 1h kind, its 1h stop and a 1h trail, and nothing else changed.
SWING1H = {"strategy": {**SWING["strategy"], "kinds": ["swing1h"], "stop_basis": "1h"}, "risk": dict(SWING["risk"]),
           "exits": {**SWING["exits"], "trail_tf": "1h"}}
LONG_HOLD = {"swing": SWING, "swing1h": SWING1H}

# Spec section 4: each book differs from base in exactly one way (the long-hold books: in every way listed above).
DIFFERS = {
    "base": {},
    "loose": {("strategy", "ignore_blockers"): ["regime", "structure", "daily"], ("strategy", "min_score"): 55,
              ("strategy", "kinds"): ["breakout", "pullback", "reclaim", "donchian"]},
    "score70": {("strategy", "min_score"): 70},
    "score80": {("strategy", "min_score"): 80},
    "confirm": {("strategy", "require_confirm"): True},
    "stop5m": {("strategy", "stop_basis"): "5m", ("risk", "max_cost_share"): 0.45},
    "retest": {("strategy", "entry_mode"): "retest"},
    "no_be": {("exits", "breakeven_at_r"): None},
    "quick": {("exits", "max_hold_trailing_h"): 4},
    "ride": {("exits", "max_hold_trailing_h"): 48},
    "fixed10": {("risk", "size_mode"): "fixed"},                 # its leverage 10 is the base value already
    "conviction": {("risk", "risk_by_score"): [[60, 10.0], [72, 15.0], [84, 25.0]]},
    "scale": {("exits", "partial_at"): "level", ("exits", "be_after_partial"): True},
    "flat_events": {("exits", "event_policy"): "flatten"},
    "night": {("strategy", "hours_pt"): [0, 4]},
    **{name: {(section, key): value for section, keys in pinned.items() for key, value in keys.items()
              if PERPS_DEFAULTS[section][key] != value} for name, pinned in LONG_HOLD.items()},
}


@pytest.mark.parametrize("name", BOOKS)
def test_each_book_differs_from_base_as_the_spec_table_says(name):
    assert changes(perps_section_config(None), name) == DIFFERS[name]


def test_base_is_the_owners_method():
    pcfg = perps_section_config(None)
    base = variant_config(pcfg, "base")
    risk, strategy, exits = base["risk"], base["strategy"], base["exits"]
    assert base["name"] == "base"
    assert (strategy["min_score"], strategy["stop_basis"]) == (60, "15m")
    assert (risk["margin_usd"], risk["size_mode"], risk["max_loss_usd"]) == (100.0, "fit_leverage", 15.0)
    assert risk["leverage_ladder"] == [20, 10, 5]
    assert (exits["breakeven_at_r"], exits["breakeven_needs_swing"]) == (1.5, True)
    assert (exits["trail_mode"], exits["trail_atr_mult"], exits["trail_tf"]) == ("chandelier", 3.0, "15m")
    assert (exits["max_hold_h"], exits["max_hold_trailing_h"]) == (4, 12)
    assert exits["event_policy"] == "protect"
    assert strategy["retest_minutes"] == 30          # the retest book's limit is valid 30 minutes
    assert exits["partial_fallback_r"] == 2.0        # the scale book's target with open sky
    # loose also trades the first draft's 1-hour Donchian: 12 decision bars of 5m
    assert strategy["breakout_lookback"] * TF_SECONDS[pcfg["decision_tf"]] == 3600


def test_portfolio_limits_are_the_same_in_every_book_but_the_long_hold_ones():
    for book in variants(perps_section_config(None)):
        want = (200.0, 400.0) if book["name"] in LONG_HOLD else (30.0, 45.0)
        assert (book["risk"]["cluster_risk_usd"], book["risk"]["daily_loss_usd"]) == want, book["name"]


# --- the long-hold book -----------------------------------------------------------------------------

def test_the_swing_book_changes_base_in_the_ways_its_rules_need():
    # the pinned values that happen to equal a default are not differences; all of these are
    assert set(DIFFERS["swing"]) == {
        ("strategy", "kinds"), ("strategy", "stop_basis"), ("strategy", "min_score"), ("strategy", "min_rr"),
        ("strategy", "ignore_blockers"), ("risk", "leverage_ladder"), ("risk", "max_loss_usd"),
        ("risk", "min_notional_usd"), ("risk", "max_open_positions"), ("risk", "max_same_direction"),
        ("risk", "cluster_risk_usd"), ("risk", "daily_loss_usd"), ("risk", "cooldown_after_loss_min"),
        ("risk", "losing_streak_pause"), ("exits", "breakeven_at_r"), ("exits", "trail_after_r"),
        ("exits", "trail_atr_mult"), ("exits", "trail_tf"), ("exits", "min_trail_atr"), ("exits", "min_trail_r"),
        ("exits", "flip_tighten_atr"), ("exits", "max_hold_h"), ("exits", "max_hold_trailing_h"),
        ("exits", "event_policy")}
    # the 1h book differs from the 4h one in its kind, its stop basis and its trail's bars, and nothing else
    assert set(DIFFERS["swing1h"]) == set(DIFFERS["swing"])
    assert {k: v for k, v in DIFFERS["swing1h"].items() if DIFFERS["swing"][k] != v} == {
        ("strategy", "kinds"): ["swing1h"], ("strategy", "stop_basis"): "1h", ("exits", "trail_tf"): "1h"}


RETUNED = {      # a base turned every way the long-hold books must not follow
    "risk": {"size_mode": "fit_margin", "margin_usd": 250.0, "leverage_ladder": [25, 20, 10, 5, 3],
             "max_loss_usd": 15.0, "risk_by_score": [[60, 10.0], [80, 15.0]], "min_notional_usd": 300.0,
             "liq_buffer": 3.0, "max_open_positions": 2, "max_same_direction": 1, "cluster_risk_usd": 120.0,
             "daily_loss_usd": 300.0, "cooldown_after_loss_min": 5, "reentry_max": 2,
             "losing_streak_pause": [8, 15]},
    "strategy": {"kinds": ["breakout", "pullback", "reclaim", "donchian"], "min_score": 70, "min_rr": 1.0,
                 "ignore_blockers": ["daily"], "require_confirm": True, "min_volume_z": 0.5, "hours_pt": [6, 14],
                 "entry_mode": "retest"},
    "exits": {"breakeven_at_r": 2.0, "trail_mode": "swing", "trail_after_r": 1.5, "trail_atr_mult": 6.0,
              "trail_tf": "5m", "min_trail_atr": 2.0, "min_trail_r": 0.5, "flip_tighten_atr": 3.0,
              "partial_at": 2.0, "max_hold_h": 24, "max_hold_trailing_h": 96, "time_stop_h": 6,
              "event_policy": "flatten"},
}


@pytest.mark.parametrize("name", sorted(LONG_HOLD))
@pytest.mark.parametrize("section", [None, RETUNED], ids=["defaults", "retuned base"])
def test_a_long_hold_book_keeps_its_own_rules_whatever_base_is_set_to(section, name):
    pcfg = perps_section_config(section)
    book = variant_config(pcfg, name)
    for part, want in LONG_HOLD[name].items():
        assert {key: book[part][key] for key in want} == want, part
    if section:                                     # the retuned base really differs in every pinned setting
        base = variant_config(pcfg, "base")
        assert not [(part, key) for part, want in LONG_HOLD[name].items() for key in want
                    if base[part][key] == want[key]]


def test_config_yaml_may_still_retune_a_long_hold_book():
    pcfg = perps_section_config({"variants": {"swing": {"exits": {"trail_atr_mult": 12.0}},
                                              "swing1h": {"exits": {"trail_atr_mult": 15.0}}}})
    exits = variant_config(pcfg, "swing")["exits"]
    assert (exits["trail_atr_mult"], exits["trail_tf"], exits["max_hold_h"]) == (12.0, "4h", None)
    exits = variant_config(pcfg, "swing1h")["exits"]
    assert (exits["trail_atr_mult"], exits["trail_tf"], exits["max_hold_h"]) == (15.0, "1h", None)


def test_the_swing_kind_and_the_4h_stop_only_go_together():
    # a swing setup carries the 4h stop and no other, and no other kind carries one: a book set to one
    # without the other would refuse every setup it was meant to trade
    rejected({"strategy": {"kinds": ["breakout", "swing"]}},
             "perps setting strategy.kinds lists swing, whose only stop is the 4h one: set strategy.stop_basis to 4h")
    rejected({"strategy": {"stop_basis": "4h"}},
             "perps setting strategy.stop_basis 4h is the swing kind's stop: strategy.kinds must be [swing]")
    rejected({"variants": {"swing": {"strategy": {"kinds": ["swing", "breakout"]}}}},
             "perps setting variants.swing.strategy.stop_basis 4h is the swing kind's stop")
    rejected({"variants": {"swing": {"strategy": {"stop_basis": "15m"}}}},
             "perps setting variants.swing.strategy.kinds lists swing")
    rejected({"variants": {"loose": {"strategy": {"kinds": ["breakout", "swing"]}}}},
             "perps setting variants.loose.strategy.kinds lists swing")


def test_the_swing1h_kind_and_the_1h_stop_only_go_together():
    rejected({"strategy": {"kinds": ["breakout", "swing1h"]}},
             "perps setting strategy.kinds lists swing1h, whose only stop is the 1h one: set strategy.stop_basis to 1h")
    rejected({"strategy": {"stop_basis": "1h"}},
             "perps setting strategy.stop_basis 1h is the swing1h kind's stop: strategy.kinds must be [swing1h]")
    rejected({"variants": {"swing1h": {"strategy": {"stop_basis": "4h"}}}},
             "perps setting variants.swing1h.strategy.stop_basis 4h is the swing kind's stop")
    rejected({"variants": {"swing1h": {"strategy": {"stop_basis": "15m"}}}},
             "perps setting variants.swing1h.strategy.kinds lists swing1h")
    # one book cannot trade both: each kind has its own stop, and a book has one basis
    rejected({"variants": {"swing": {"strategy": {"kinds": ["swing", "swing1h"]}}}},
             "perps setting variants.swing.strategy.stop_basis 4h is the swing kind's stop")
    rejected({"variants": {"swing1h": {"strategy": {"kinds": ["swing1h", "swing"]}}}},
             "perps setting variants.swing1h.strategy.stop_basis 1h is the swing1h kind's stop")


def test_variant_config_shape_and_independence():
    pcfg = perps_section_config(None)
    book = variant_config(pcfg, "stop5m")
    assert set(book) == {"name", "risk", "strategy", "exits"}
    assert book["name"] == "stop5m"
    book["risk"]["max_cost_share"] = 0.9
    book["strategy"]["kinds"].append("donchian")
    assert pcfg["variants"]["stop5m"]["risk"]["max_cost_share"] == 0.45
    assert pcfg["strategy"]["kinds"] == ["breakout", "pullback", "reclaim"]
    assert [v["name"] for v in variants(pcfg)] == list(BOOKS)
    with pytest.raises(KeyError, match="nobook"):
        variant_config(pcfg, "nobook")


@pytest.mark.parametrize("name", ["base2", "Base", "score90", "night ", "stop_5m"], ids=repr)
def test_an_unregistered_book_is_rejected(name):
    rejected({"variants": {name: {"strategy": {"min_score": 65}}}}, f"perps book {name!r} is not registered")


def test_removing_an_unregistered_book_is_rejected_too():
    """A typo in a removal would leave the intended book running."""
    rejected({"variants": {"nite": False}}, "perps book 'nite' is not registered")


def test_pass_keys_are_the_spec_list():
    assert PASS_KEYS == frozenset({"min_score", "kinds", "require_confirm", "min_volume_z", "hours_pt",
                                   "ignore_blockers", "entry_mode", "retest_minutes", "stop_basis", "min_rr"})


PASS_OVERRIDES = {
    "min_score": ({"strategy": {"min_score": 65}}, 65),
    "kinds": ({"strategy": {"kinds": ["reclaim"]}}, ["reclaim"]),
    "require_confirm": ({"strategy": {"require_confirm": True}}, True),
    "min_volume_z": ({"strategy": {"min_volume_z": 0.5}}, 0.5),
    "hours_pt": ({"strategy": {"hours_pt": [1, 5]}}, [1, 5]),
    "ignore_blockers": ({"strategy": {"ignore_blockers": ["funding"]}}, ["funding"]),
    "entry_mode": ({"strategy": {"entry_mode": "retest"}}, "retest"),
    "retest_minutes": ({"strategy": {"retest_minutes": 45}}, 45),
    "stop_basis": ({"strategy": {"stop_basis": "5m"}, "risk": {"max_cost_share": 0.45}}, "5m"),
    "min_rr": ({"strategy": {"min_rr": 0}}, 0),     # the room a book asks for is its own filter
}


def test_every_pass_key_has_a_case():
    assert set(PASS_OVERRIDES) == PASS_KEYS


@pytest.mark.parametrize("key", sorted(PASS_KEYS))
def test_a_book_may_change_a_pass_level_strategy_key(key):
    override, expected = PASS_OVERRIDES[key]
    pcfg = perps_section_config({"variants": {"score70": override}})
    assert variant_config(pcfg, "score70")["strategy"][key] == expected
    assert pcfg["strategy"][key] == PERPS_DEFAULTS["strategy"][key]        # base keeps its own value


@pytest.mark.parametrize("key, value", [
    ("bias_min", 0.5), ("trend_weights", {"1h": 4}), ("ema_fast", 10), ("chase_atr", 1.0),
    ("weights", {"trend": 30}), ("stop_min_atr", 0.5), ("news_guard", "enforce"),
    ("swing_lookback", 20), ("swing_stop_atr", 2.0),     # every book reads the same 4h breakout and stop
    ("swing1h_lookback", 60), ("swing1h_stop_atr", 2.0),         # and the same 1h one
    ("min_scor", 75),                               # a typo inside a book is refused as well
])
def test_a_book_that_changes_the_shared_signal_is_rejected(key, value):
    rejected({"variants": {"score70": {"strategy": {key: value}}}},
             f"perps variants.score70.strategy.{key} changes the shared signal: set it in the base strategy")


def test_a_book_set_to_false_is_removed():
    pcfg = perps_section_config({"variants": {"night": False, "ride": False}})
    kept = tuple(b for b in BOOKS if b not in ("night", "ride"))
    assert tuple(pcfg["variants"]) == kept
    assert tuple(v["name"] for v in variants(pcfg)) == kept
    with pytest.raises(KeyError):
        variant_config(pcfg, "night")


def test_the_base_book_cannot_be_removed():
    rejected({"variants": {"base": False}}, "perps.variants must keep the base book")


def test_removing_every_book_is_rejected():
    rejected({"variants": {name: False for name in BOOKS}}, "perps.variants needs at least one book")


def test_trade_books_must_name_books_that_are_kept():
    assert perps_section_config({"alerts": {"trade_books": ["base", "night"]}})["alerts"]["trade_books"] \
        == ["base", "night"]
    rejected({"variants": {"night": False}, "alerts": {"trade_books": ["base", "night"]}},
             "perps alerts.trade_books must list books from perps.variants")
    rejected({"alerts": {"trade_books": ["nite"]}}, "alerts.trade_books")


def test_open_books_names_the_books_that_may_open_trades():
    assert perps_section_config({})["open_books"] is None                       # every book, as before
    two = perps_section_config({"open_books": ["swing", "swing1h"]})
    assert two["open_books"] == ["swing", "swing1h"]
    assert tuple(two["variants"]) == BOOKS                                      # the others stay: they hold trades
    assert perps_section_config({"open_books": []})["open_books"] == []         # nothing opens: a full pause


@pytest.mark.parametrize("books", ["swing", {"swing": True}, ["swnig"], ["swing", "swing"], [["swing"]], [None], 3, False],
                         ids=str)
def test_open_books_takes_distinct_names_of_books_that_are_kept(books):
    rejected({"open_books": books}, "perps setting open_books must")


def test_open_books_cannot_name_a_removed_book():
    rejected({"variants": {"night": False}, "open_books": ["night"]}, "perps setting open_books must")


def test_guides_names_the_book_a_book_follows():
    assert perps_section_config({})["guides"] == {}                             # no book follows another
    one = perps_section_config({"guides": {"base": "swing"}})
    assert one["guides"] == {"base": "swing"}
    assert tuple(one["variants"]) == BOOKS
    two = perps_section_config({"guides": {"base": "swing", "loose": "swing"}})  # one book may lead several
    assert two["guides"] == {"base": "swing", "loose": "swing"}


@pytest.mark.parametrize("guides", [["base", "swing"], "swing", {"base": "swnig"}, {"bsae": "swing"}, {"base": None},
                                    {"base": ["swing"]}, {"base": "base"}, {"base": "swing", "swing": "swing1h"},
                                    3, False], ids=str)
def test_guides_maps_a_kept_book_to_another_kept_book_that_follows_none(guides):
    rejected({"guides": guides}, "perps setting guides must")


def test_guides_cannot_name_a_removed_book():
    rejected({"variants": {"night": False}, "guides": {"base": "night"}}, "perps setting guides must")
    rejected({"variants": {"night": False}, "guides": {"night": "swing"}}, "perps setting guides must")


def test_setup_is_a_short_name_for_these_settings():
    assert perps_section_config({})["setup"] == ""
    assert perps_section_config({"setup": "07 Long holds only"})["setup"] == "07 Long holds only"


@pytest.mark.parametrize("name", [7, None, ["07"], "x" * 41, "07\nLong holds", " 07 Long holds "], ids=repr)
def test_setup_must_be_one_short_line_of_text(name):
    rejected({"setup": name}, "perps setting setup must be a name of at most 40 characters")


def test_fresh_start_marks_a_setup_that_begins_from_nothing():
    assert perps_section_config({})["fresh_start"] is None                      # carry on with the record, as before
    assert perps_section_config({"fresh_start": None})["fresh_start"] is None
    assert perps_section_config({"fresh_start": "08"})["fresh_start"] == "08"
    assert perps_section_config({"fresh_start": "2027-01.b_2"})["fresh_start"] == "2027-01.b_2"
    assert perps_section_config({"fresh_start": "x" * 32})["fresh_start"] == "x" * 32


@pytest.mark.parametrize("mark", [8, 8.0, True, False, "", "../08", "08/x", ".08", "-08", "08 fresh", "08\n", "x" * 33,
                                  ["08"], {"08": True}], ids=repr)
def test_fresh_start_must_be_a_short_plain_word(mark):
    """It becomes a folder name (data/perps-archive/before-<mark>), and YAML reads a bare 07 as the number 7."""
    rejected({"fresh_start": mark}, "perps setting fresh_start must be null or a short plain word in quotes")


def test_a_book_set_to_null_keeps_its_registered_overrides():
    pcfg = perps_section_config({"variants": {"night": None}})
    assert variant_config(pcfg, "night")["strategy"]["hours_pt"] == [0, 4]


@pytest.mark.parametrize("value", [True, 0, "off", ["exits"]], ids=repr)
def test_a_book_must_be_a_mapping_or_false(value):
    rejected({"variants": {"night": value}}, "perps variant night must be a mapping of sections, or false to remove it")


@pytest.mark.parametrize("section, words", [
    ({"variants": {"score70": {"strategy": {"min_score": 120}}}}, "variants.score70.strategy.min_score must be <= 100"),
    ({"variants": {"quick": {"exits": {"max_hold_trailing_h": 0}}}},
     "variants.quick.exits.max_hold_trailing_h must be > 0"),
    ({"variants": {"fixed10": {"risk": {"leverage": 41}}}}, "variants.fixed10.risk.leverage must be <= 40"),
    ({"variants": {"conviction": {"risk": {"risk_by_score": [[72, 15.0], [60, 10.0]]}}}},
     "variants.conviction.risk.risk_by_score must ascend by score"),
    ({"variants": {"scale": {"exits": {"partial_at": None}}}},
     "variants.scale.exits.be_after_partial needs exits.partial_at"),
], ids=["score", "hold", "leverage", "risk_by_score", "partial"])
def test_book_overrides_are_validated_like_the_base(section, words):
    rejected(section, words)


# --- long-hold exits --------------------------------------------------------------------------------

def test_exits_take_a_4h_trail_and_a_switched_off_flip_rule():
    exits = perps_section_config({"exits": {"trail_tf": "4h", "flip_tighten_atr": None}})["exits"]
    assert (exits["trail_tf"], exits["flip_tighten_atr"]) == ("4h", None)
    rejected({"exits": {"trail_tf": "1d"}}, "perps setting exits.trail_tf must be one of")
    rejected({"exits": {"flip_tighten_atr": 0}}, "perps setting exits.flip_tighten_atr must be > 0")
    rejected({"exits": {"trail_atr_mult": None}}, "perps setting exits.trail_atr_mult must be a finite number")


# --- the 4h breakout (swing) ------------------------------------------------------------------------

def test_swing_signal_defaults():
    strategy = perps_section_config(None)["strategy"]
    assert (strategy["swing_lookback"], strategy["swing_stop_atr"]) == (30, 3.0)
    assert strategy["allowed_regimes"]["swing"] == ["trend", "range", "chop", "unknown"]
    assert "swing" not in strategy["kinds"]                    # only a book that asks for it trades it


def test_swing1h_signal_defaults_are_the_4h_rule_over_the_same_five_days():
    strategy = perps_section_config(None)["strategy"]
    assert (strategy["swing1h_lookback"], strategy["swing1h_stop_atr"]) == (120, 3.0)
    assert strategy["swing1h_lookback"] * 3600 == strategy["swing_lookback"] * 4 * 3600      # five days each
    assert strategy["allowed_regimes"]["swing1h"] == ["trend", "range", "chop", "unknown"]
    assert "swing1h" not in strategy["kinds"]


@pytest.mark.parametrize("section, words", [
    ({"strategy": {"swing_lookback": 1}}, "perps setting strategy.swing_lookback must be >= 2"),
    ({"strategy": {"swing_lookback": 251}}, "perps setting strategy.swing_lookback must be <= 250"),
    ({"strategy": {"swing_stop_atr": 0}}, "perps setting strategy.swing_stop_atr must be > 0"),
    ({"strategy": {"swing_stop_atr": None}}, "perps setting strategy.swing_stop_atr must be a finite number"),
    ({"strategy": {"swing_stop_atr": "3"}}, "perps setting strategy.swing_stop_atr must be a finite number"),
    ({"strategy": {"swing1h_lookback": 1}}, "perps setting strategy.swing1h_lookback must be >= 2"),
    ({"strategy": {"swing1h_lookback": 251}}, "perps setting strategy.swing1h_lookback must be <= 250"),
    ({"strategy": {"swing1h_stop_atr": 0}}, "perps setting strategy.swing1h_stop_atr must be > 0"),
    ({"strategy": {"swing1h_stop_atr": None}}, "perps setting strategy.swing1h_stop_atr must be a finite number"),
], ids=["lookback", "lookback-long", "stop-zero", "stop-null", "stop-text", "1h-lookback", "1h-lookback-long",
        "1h-stop-zero", "1h-stop-null"])
def test_bad_swing_signal_settings_are_rejected(section, words):
    rejected(section, words)


def test_swing_stop_takes_any_positive_multiple():
    for good in (0.5, 2, 4.5):
        assert perps_section_config({"strategy": {"swing_stop_atr": good}})["strategy"]["swing_stop_atr"] == good


@pytest.mark.parametrize("kind", ["swing", "swing1h"])
def test_no_accepted_long_hold_window_is_wider_than_the_bars_a_fresh_start_holds(kind):
    """A long-hold kind reads its lookback of bars plus the one that just closed and never bridges a hole, so
    the widest lookback config accepts has to fit in what the bot loads at start and keeps. Otherwise the book
    would trade nothing for days after every deploy."""
    from ctmc.perps.bars import DEFAULT_MAXLEN
    from ctmc.perps.engine import SEED_BARS
    from ctmc.perps.models import SWING_TFS

    tf, key = SWING_TFS[kind], f"{kind}_lookback"
    held = min(SEED_BARS[tf], DEFAULT_MAXLEN[tf])
    with pytest.raises(ValueError):                 # `held` bars before the last one would need held + 1
        perps_section_config({"strategy": {key: held}})
    assert perps_section_config({"strategy": {key: 250}})["strategy"][key] + 1 <= held


# --- whole numbers ----------------------------------------------------------------------------------

# Counts and minutes (spec section 4), each with a valid whole number other than its default.
WHOLE_NUMBERS = [
    (("risk", "max_open_positions"), 4),
    (("risk", "max_same_direction"), 3),
    (("risk", "cooldown_after_loss_min"), 45),
    (("strategy", "retest_minutes"), 20),
    (("strategy", "breakout_lookback"), 6),
    (("strategy", "swing_lookback"), 20),
    (("strategy", "swing1h_lookback"), 60),
    (("strategy", "ema_fast"), 12),                 # EMA periods count bars
    (("strategy", "ema_slow"), 40),
    (("exits", "event_exit_min"), 10),
    (("alerts", "max_per_hour"), 4),
    (("news", "max_items"), 200),
    (("polymarket", "keep_per_group"), 3),
    (("volume_baseline", "weekday_samples"), 12),
    (("volume_baseline", "weekend_samples"), 6),
    (("volume_baseline", "min_samples"), 4),
    (("backtest", "warmup_days"), 30),
    (("retention_days", "decisions"), 30),
    (("retention_days", "bars_1m"), 60),
    (("retention_days", "ctx"), 60),
    (("retention_days", "other"), 200),
]


@pytest.mark.parametrize("path, good", WHOLE_NUMBERS, ids=[".".join(p) for p, _ in WHOLE_NUMBERS])
def test_whole_number_settings_take_ints_only(path, good):
    assert dig(perps_section_config(nest(path, good)), path) == good
    name = ".".join(path)
    # 2.5 is a typo; 2.0 is refused as well (the code wants an int, not an integral float); a bool is no count.
    for bad in (good + 0.5, float(good), True, str(good)):
        rejected(nest(path, bad), f"perps setting {name} must be a whole number")


@pytest.mark.parametrize("pause", [[3, 120], [1, 0]], ids=repr)
def test_losing_streak_pause_takes_whole_numbers(pause):
    assert perps_section_config({"risk": {"losing_streak_pause": pause}})["risk"]["losing_streak_pause"] == pause


@pytest.mark.parametrize("pause, index", [([2.5, 120], 0), ([3, 7.5], 1), ([3.0, 120], 0), ([3, 120.0], 1),
                                          ([True, 120], 0)], ids=repr)
def test_losing_streak_pause_rejects_fractions(pause, index):
    rejected({"risk": {"losing_streak_pause": pause}},
             f"perps setting risk.losing_streak_pause[{index}] must be a whole number")


@pytest.mark.parametrize("section, name", [
    ({"variants": {"retest": {"strategy": {"retest_minutes": 7.5}}}}, "variants.retest.strategy.retest_minutes"),
    ({"variants": {"no_be": {"exits": {"event_exit_min": 2.5}}}}, "variants.no_be.exits.event_exit_min"),
    ({"variants": {"fixed10": {"risk": {"max_open_positions": 2.5}}}}, "variants.fixed10.risk.max_open_positions"),
    ({"variants": {"fixed10": {"risk": {"losing_streak_pause": [2.5, 60]}}}},
     "variants.fixed10.risk.losing_streak_pause[0]"),
], ids=["retest", "no_be", "fixed10", "streak"])
def test_whole_numbers_are_checked_inside_books(section, name):
    rejected(section, f"perps setting {name} must be a whole number")


# --- portfolio limits -------------------------------------------------------------------------------

@pytest.mark.parametrize("key", ["cluster_risk_usd", "daily_loss_usd"])
@pytest.mark.parametrize("bad", [None, 0, 0.0, -45.0, "30", True, math.nan, math.inf], ids=repr)
def test_portfolio_limits_must_be_numbers_above_zero(key, bad):
    rejected({"risk": {key: bad}}, f"perps setting risk.{key} must be")


@pytest.mark.parametrize("key", ["cluster_risk_usd", "daily_loss_usd"])
def test_portfolio_limits_take_any_positive_number(key):
    for good in (0.01, 30, 1e6):
        assert perps_section_config({"risk": {key: good}})["risk"][key] == good
    rejected({"variants": {"fixed10": {"risk": {key: None}}}},
             f"perps setting variants.fixed10.risk.{key} must be a finite number")


# --- costs ------------------------------------------------------------------------------------------

def test_cost_frac_at_the_default_costs():
    assert cost_frac(COSTS) == pytest.approx(0.0017)              # 2 x 0.05% taker + 2 + 5 bps slippage
    assert cost_frac(COSTS, None) == cost_frac(COSTS, 0.0) == cost_frac(COSTS)
    assert cost_frac(COSTS, 0.0004) == pytest.approx(0.0021)      # a known spread adds once


def test_cost_floor_at_the_default_costs():
    assert cost_floor(COSTS, 0.25) == pytest.approx(0.005406)              # base: 15m stops from 0.54%
    assert cost_floor(COSTS, 0.45) == pytest.approx(0.002323, abs=5e-7)    # stop5m: fees up to 45% of R
    assert cost_floor(COSTS, 0.25, 0.0004) == pytest.approx(0.007038)      # a known spread widens it
    assert cost_floor(COSTS, 0.25, None) == cost_floor(COSTS, 0.25, 0.0)


def test_cost_floor_keeps_costs_at_the_share_of_the_planned_loss():
    """At the floor less its 2% headroom, costs are exactly max_cost_share of the planned loss."""
    for share in (0.25, 0.45, 0.8):
        for spread in (None, 0.0003):
            d = cost_floor(COSTS, share, spread) / 1.02
            planned = d + 2 * COSTS["taker_fee"] + COSTS["stop_slippage_bps"] / 1e4
            assert cost_frac(COSTS, spread) / planned == pytest.approx(share)
    assert cost_floor(COSTS, 0.45) < cost_floor(COSTS, 0.25) < cost_floor(COSTS, 0.1)


def test_cost_floor_is_never_negative():
    free = {**COSTS, "taker_fee": 0.0, "entry_slippage_bps": 0.0, "stop_slippage_bps": 0.0}
    assert cost_frac(free) == 0.0
    assert cost_floor(free, 0.25) == 0.0
    assert cost_floor({**COSTS, "entry_slippage_bps": 0.0}, 1.0) == pytest.approx(0.0, abs=1e-15)


def test_leverage_bands_quoted_in_the_spec():
    """$100 margin: planned loss about 100 x L x (stop + 0.15%), which fits $15 up to 0.60% at 20x,
    1.35% at 10x and 2.85% at 5x."""
    per_notional = 2 * COSTS["taker_fee"] + COSTS["stop_slippage_bps"] / 1e4
    assert per_notional == pytest.approx(0.0015)
    for lev, widest in ((20, 0.0060), (10, 0.0135), (5, 0.0285)):
        assert PERPS_DEFAULTS["risk"]["margin_usd"] * lev * (widest + per_notional) \
            == pytest.approx(PERPS_DEFAULTS["risk"]["max_loss_usd"])


def test_a_cost_floor_above_five_percent_is_rejected():
    assert cost_floor(COSTS, 0.034) < 0.05 < cost_floor(COSTS, 0.033)
    assert perps_section_config({"risk": {"max_cost_share": 0.034}})["risk"]["max_cost_share"] == 0.034
    rejected({"risk": {"max_cost_share": 0.033}},
             "perps settings risk.max_cost_share 0.033 with these costs needs stops wider than 5.1%")
    rejected({"costs": {"taker_fee": 0.01}}, "needs stops wider than 6.4%")
    rejected({"variants": {"fixed10": {"risk": {"max_cost_share": 0.02}}}},
             "perps settings variants.fixed10.risk.max_cost_share 0.02")


def test_a_5m_stop_book_below_its_cost_floor_is_rejected():
    rejected({"variants": {"stop5m": {"risk": {"max_cost_share": 0.25}}}},
             "perps setting variants.stop5m.risk.min_stop_pct 0.25% is below the cost floor 0.54% for 5m stops")
    rejected({"variants": {"stop5m": {"risk": {"min_stop_pct": 0.002}}}},
             "variants.stop5m.risk.min_stop_pct 0.20% is below the cost floor 0.23%")
    rejected({"strategy": {"stop_basis": "5m"}}, "perps setting risk.min_stop_pct 0.25% is below the cost floor")
    at_floor = cost_floor(COSTS, 0.45)
    pcfg = perps_section_config({"variants": {"stop5m": {"risk": {"min_stop_pct": at_floor}}}})
    assert variant_config(pcfg, "stop5m")["risk"]["min_stop_pct"] == at_floor      # exactly at the floor is fine


def test_15m_stops_may_sit_below_the_cost_floor():
    """A tight 15m stop is widened to the cost floor, never skipped, so its noise floor may be lower."""
    assert PERPS_DEFAULTS["risk"]["min_stop_pct"] < cost_floor(COSTS, PERPS_DEFAULTS["risk"]["max_cost_share"])
    pcfg = perps_section_config({"risk": {"min_stop_pct": 0.001},
                                 "variants": {"stop5m": {"risk": {"min_stop_pct": 0.0025}}}})
    assert pcfg["risk"]["min_stop_pct"] == 0.001


# --- timing -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("section, ok", [
    ({"grace_s": 9.5}, True),
    ({"grace_s": 0}, True),
    ({"decision_max_delay_s": 2.5}, True),
    ({"grace_s": 10}, False),                       # equal: every decision would arrive too late
    ({"grace_s": 12, "decision_max_delay_s": 11}, False),
    ({"decision_max_delay_s": 2.0}, False),
    ({"decision_max_delay_s": 1}, False),
], ids=repr)
def test_grace_must_stay_below_the_decision_delay(section, ok):
    if ok:
        perps_section_config(section)
    else:
        rejected(section, "perps setting grace_s must be below decision_max_delay_s")


# --- time zones -------------------------------------------------------------------------------------

@pytest.mark.parametrize("tz", [None, "UTC", "America/New_York", "Europe/London", "Asia/Tokyo"])
def test_volume_baseline_tz_takes_null_or_a_zone_name(tz):
    assert perps_section_config({"volume_baseline": {"tz": tz}})["volume_baseline"]["tz"] == tz


@pytest.mark.parametrize("tz", ["Mars/Olympus", "", "../etc/passwd", 5, ["UTC"]], ids=repr)
def test_volume_baseline_tz_rejects_unknown_zones(tz):
    rejected({"volume_baseline": {"tz": tz}}, f"perps volume_baseline.tz {tz!r} is not a known time zone")


@pytest.mark.parametrize("tz", ["Mars/Olympus", "", 5, None], ids=repr)
def test_timezone_rejects_unknown_zones(tz):
    rejected({"timezone": tz}, f"perps.timezone {tz!r} is not a known time zone")


# --- news, Polymarket and alerts --------------------------------------------------------------------

@pytest.mark.parametrize("section, name", [
    ({"news": {"calendar_url": "http://calendar.example/week.json"}}, "news.calendar_url"),
    ({"news": {"calendar_url": None}}, "news.calendar_url"),
    ({"news": {"rss": ["https://feeds.example/a", "http://feeds.example/b"]}}, "news.rss"),
    ({"news": {"rss": ["ftp://feeds.example/a"]}}, "news.rss"),
    ({"polymarket": {"url": "http://markets.example/markets"}}, "polymarket.url"),
    ({"polymarket": {"url": "https//markets.example/markets"}}, "polymarket.url"),
    ({"polymarket": {"url": "https://" + "a" * 493}}, "polymarket.url"),        # over 500 characters
], ids=["calendar-http", "calendar-null", "rss-http", "rss-ftp", "polymarket-http", "polymarket-typo",
        "polymarket-long"])
def test_feed_urls_must_be_https(section, name):
    rejected(section, f"perps setting {name} must be an https:// URL")


def test_feed_urls_up_to_500_characters_load():
    url = "https://" + "a" * 492
    assert perps_section_config({"polymarket": {"url": url}})["polymarket"]["url"] == url


def test_rss_takes_at_most_twenty_feeds():
    twenty = [f"https://feeds.example/{i}" for i in range(20)]
    assert perps_section_config({"news": {"rss": twenty}})["news"]["rss"] == twenty
    assert perps_section_config({"news": {"rss": []}})["news"]["rss"] == []
    rejected({"news": {"rss": twenty + ["https://feeds.example/x"]}}, "news.rss must be a list of at most 20 feed URLs")
    rejected({"news": {"rss": "https://feeds.example/a"}}, "news.rss must be a list")


def test_news_and_polymarket_defaults():
    """Headlines are polled every 5 minutes; Polymarket is read from the keyset list (6.15)."""
    assert PERPS_DEFAULTS["news"]["rss_poll_s"] == 300
    assert PERPS_DEFAULTS["polymarket"]["url"] == "https://gamma-api.polymarket.com/markets/keyset"
    pcfg = perps_section_config({})
    assert pcfg["news"]["rss_poll_s"] == 300
    assert pcfg["polymarket"]["url"] == "https://gamma-api.polymarket.com/markets/keyset"


POLL_FLOORS = [(("news", "calendar_poll_s"), 300), (("news", "rss_poll_s"), 30),
               (("polymarket", "poll_s"), 30), (("alerts", "poll_s"), 30)]


@pytest.mark.parametrize("path, floor", POLL_FLOORS, ids=[".".join(p) for p, _ in POLL_FLOORS])
def test_poll_intervals_have_floors(path, floor):
    assert dig(perps_section_config(nest(path, floor)), path) == floor
    for bad in (floor - 0.5, 0, -30, None, "60"):
        rejected(nest(path, bad), f"perps setting {'.'.join(path)} must be")


# --- other values -----------------------------------------------------------------------------------

@pytest.mark.parametrize("section, words", [
    ({"enabled": "yes"}, "perps setting enabled must be true or false"),
    ({"enabled": 1}, "perps setting enabled must be true or false"),
    ({"symbols": ["BTC", "XYZ"]}, "perps.symbols must be distinct values"),
    ({"symbols": ["BTC", "BTC"]}, "perps.symbols must be distinct values"),
    ({"symbols": []}, "perps.symbols must be distinct values"),
    ({"symbols": "BTC"}, "perps.symbols must be distinct values"),
    ({"decision_tf": "4h"}, "perps setting decision_tf must be one of"),
    ({"maintenance_margin": {"BTC": 0.025}}, "perps maintenance_margin.BTC must be below 1 / max_leverage"),
    ({"sources": {"bars": ["bybit"]}}, "perps setting sources.bars must hold distinct values"),
    ({"sources": {"bars": []}}, "perps setting sources.bars must be a non-empty list"),
    ({"risk": {"leverage_ladder": [10, 20, 5]}}, "perps setting risk.leverage_ladder must descend"),
    ({"risk": {"leverage_ladder": [20, 20]}}, "perps setting risk.leverage_ladder must descend"),
    ({"risk": {"leverage_ladder": []}}, "perps setting risk.leverage_ladder must be a non-empty list"),
    ({"risk": {"leverage_ladder": [41, 10]}}, "perps setting risk.leverage_ladder must be <= 40"),
    ({"risk": {"risk_by_score": [[60, 0]]}}, "perps setting risk.risk_by_score loss cap must be > 0"),
    ({"risk": {"risk_by_score": [[60]]}}, "perps setting risk.risk_by_score needs [min score, loss cap] rows"),
    ({"strategy": {"weights": {"trend": 31}}}, "perps setting strategy.weights must add up to 100"),
    ({"strategy": {"ema_fast": 50}}, "perps setting strategy.ema_fast must be below ema_slow"),
    ({"strategy": {"trend_ema": {"1w": [20, 10]}}}, "perps setting strategy.trend_ema.1w must be [fast, slow]"),
    ({"strategy": {"trend_ema": {"1w": [20, 20]}}}, "perps setting strategy.trend_ema.1w must be [fast, slow]"),
    ({"strategy": {"trend_ema": {"1w": [10, 20, 30]}}}, "perps setting strategy.trend_ema.1w must be [fast, slow]"),
    ({"strategy": {"trend_ema": {"1w": "10,20"}}}, "perps setting strategy.trend_ema.1w must be [fast, slow]"),
    ({"strategy": {"trend_ema": {"1w": [2.0, 20]}}}, "perps setting strategy.trend_ema.1w must be a whole number"),
    ({"strategy": {"trend_ema": {"1w": [10, True]}}}, "perps setting strategy.trend_ema.1w must be a whole number"),
    ({"strategy": {"trend_ema": {"1w": [1, 20]}}}, "perps setting strategy.trend_ema.1w must be >= 2"),
    ({"strategy": {"trend_ema": {"1w": [10, 10 ** 400]}}},
     "perps setting strategy.trend_ema.1w must be a finite number, got an integer too large"),
    ({"strategy": {"hours_pt": [0, 25]}}, "perps setting strategy.hours_pt must be <= 24"),
    ({"strategy": {"hours_pt": [0, 4, 8]}}, "perps setting strategy.hours_pt must be [start, end) or null"),
    ({"strategy": {"ignore_blockers": ["event"]}}, "strategy.ignore_blockers must hold distinct values"),
    ({"strategy": {"kinds": []}}, "perps setting strategy.kinds must be a non-empty list"),
    ({"strategy": {"kinds": ["breakout", "breakout"]}}, "strategy.kinds must hold distinct values"),
    ({"exits": {"be_after_partial": True}}, "perps setting exits.be_after_partial needs exits.partial_at"),
    ({"exits": {"partial_at": "target"}}, "perps setting exits.partial_at must be a finite number"),
    ({"regime": {"range_adx": 30}}, "perps setting regime.range_adx must not exceed regime.trend_adx"),
    ({"events": {"windows_min": {"CPI": [30]}}}, "perps setting events.windows_min.CPI must be [before, after]"),
    ({"events": {"fixed_windows_et": [["8:25", "08:50"]]}}, "perps setting events.fixed_windows_et must hold"),
    ({"volume_baseline": {"min_samples": 9}}, "volume_baseline.min_samples must not exceed the samples kept"),
    ({"report": {"meme_watchlist": {"COIN_A": ""}}}, "perps report.meme_watchlist must map symbol -> mint"),
    ({"polymarket": {"groups": {"fed": []}}}, "polymarket.groups must map group names to non-empty keyword lists"),
    ({"polymarket": {"groups": {"fed": ["  "]}}}, "polymarket.groups must map group names to non-empty keyword"),
])
def test_other_bad_values_are_rejected(section, words):
    """Including: a safety blocker such as event can never be ignored by a book."""
    rejected(section, words)


@pytest.mark.parametrize("section, words", [
    pytest.param({"risk": {"risk_by_score": None}}, "perps setting risk.risk_by_score must be a list",
                 id="risk_by_score-null"),
    pytest.param({"risk": {"risk_by_score": 5}}, "perps setting risk.risk_by_score must be a list",
                 id="risk_by_score-number"),
    pytest.param({"risk": {"risk_by_score": {"60": 10.0}}}, "perps setting risk.risk_by_score must be a list",
                 id="risk_by_score-mapping"),
    pytest.param({"variants": {"conviction": {"risk": {"risk_by_score": None}}}},
                 "perps setting variants.conviction.risk.risk_by_score must be a list", id="book-risk_by_score-null"),
    pytest.param({"events": {"fixed_windows_et": None}},
                 "perps setting events.fixed_windows_et must be a non-empty list", id="fixed_windows_et-null"),
    pytest.param({"events": {"fixed_windows_et": "08:25-08:50"}}, "events.fixed_windows_et must be a non-empty list",
                 id="fixed_windows_et-text"),
    pytest.param({"variants": {"fixed10": {"risk": 5}}}, "perps setting variants.fixed10.risk must be a mapping",
                 id="book-risk-number"),
    pytest.param({"variants": {"no_be": {"exits": "none"}}}, "perps setting variants.no_be.exits must be a mapping",
                 id="book-exits-text"),
    pytest.param({"variants": {"score70": {"strategy": 5}}},
                 "perps setting variants.score70.strategy must be a mapping", id="book-strategy-number"),
    pytest.param({"variants": {"night": {"strategy": False}}},        # false removes whole books only
                 "perps setting variants.night.strategy must be a mapping", id="book-strategy-false"),
    pytest.param({"variants": {"scale": {"exits": ["partial_at"]}}}, "variants.scale.exits must be a mapping",
                 id="book-exits-list"),
    pytest.param({"strategy": {"ignore_blockers": [["regime"]]}}, "perps setting strategy.ignore_blockers must hold",
                 id="ignore_blockers-nested"),
    pytest.param({"alerts": {"trade_books": [["base"]]}}, "perps alerts.trade_books must list books",
                 id="trade_books-nested"),
    pytest.param({"max_leverage": {"XYZ": None}}, "perps setting max_leverage symbol must be one of",
                 id="max_leverage-extra-null"),
    # A YAML integer with hundreds of digits loads as a Python int that no float holds.
    pytest.param({"grace_s": 10 ** 400}, "perps setting grace_s must be a finite number", id="huge-int-number"),
    pytest.param({"news": {"max_items": 10 ** 400}}, "perps setting news.max_items must be a finite number",
                 id="huge-int-count"),
])
def test_malformed_values_raise_value_error(section, words):
    """A value of the wrong shape is refused with the ValueError naming it, never another exception."""
    rejected(section, words)


@pytest.mark.parametrize("section, name", [
    ({"strategy": {"kinds": [["breakout"]]}}, "strategy.kinds"),
    ({"strategy": {"kinds": ["breakout", {"pullback": 1}]}}, "strategy.kinds"),
    ({"strategy": {"allowed_regimes": {"breakout": [["trend"]]}}}, "strategy.allowed_regimes.breakout"),
    ({"strategy": {"ignore_blockers": [{"regime": True}]}}, "strategy.ignore_blockers"),
    ({"sources": {"bars": [["binance"]]}}, "sources.bars"),
    ({"sources": {"liquidations": ["okx", ["bybit"]]}}, "sources.liquidations"),
    ({"variants": {"loose": {"strategy": {"ignore_blockers": [["regime"]]}}}},
     "variants.loose.strategy.ignore_blockers"),
    ({"variants": {"loose": {"strategy": {"kinds": [{"breakout": 1}]}}}}, "variants.loose.strategy.kinds"),
], ids=["kinds", "kinds-mapping", "allowed_regimes", "ignore_blockers", "bars", "liquidations", "book-blockers",
        "book-kinds"])
def test_a_list_entry_that_cannot_be_hashed_is_refused_by_name(section, name):
    rejected(section, f"perps setting {name} must hold distinct values")


@pytest.mark.parametrize("books", [[{"base": 1}], [["base"]], ["base", {"night"}], [None], [7]], ids=repr)
def test_trade_books_entries_must_be_book_names(books):
    rejected({"alerts": {"trade_books": books}}, "perps alerts.trade_books must list books from perps.variants")


HUGE_INTS = [
    ({"grace_s": 10 ** 400}, "grace_s"),
    ({"grace_s": -10 ** 400}, "grace_s"),
    ({"risk": {"leverage": 10 ** 400}}, "risk.leverage"),
    ({"max_leverage": {"BTC": 10 ** 400}}, "max_leverage.BTC"),
    ({"strategy": {"min_score": -10 ** 400}}, "strategy.min_score"),
    ({"news": {"max_items": 10 ** 400}}, "news.max_items"),
    ({"retention_days": {"other": 10 ** 400}}, "retention_days.other"),
    ({"risk": {"losing_streak_pause": [10 ** 400, 60]}}, "risk.losing_streak_pause[0]"),
    ({"variants": {"fixed10": {"risk": {"max_open_positions": 10 ** 400}}}},
     "variants.fixed10.risk.max_open_positions"),
    ({"strategy": {"ema_slow": 10 ** 400}}, "strategy.ema_slow"),
]


@pytest.mark.parametrize("section, name", HUGE_INTS,
                         ids=[f"{name}-{'neg' if '-1' in repr(section) else 'pos'}" for section, name in HUGE_INTS])
def test_an_integer_too_large_for_a_float_is_refused_by_name(section, name):
    """Counts and numbers alike: the contract's ValueError, and a message that stays short."""
    message = rejected(section, f"perps setting {name} must be a finite number", "too large")
    assert len(message) < 200


# --- fixed event windows ------------------------------------------------------------------------------

@pytest.mark.parametrize("windows", [[["08:25", "08:50"], ["13:55", "14:45"]], [["00:00", "23:59"]],
                                     [["07:30", "08:00"]]], ids=repr)
def test_fixed_windows_take_clock_times(windows):
    assert perps_section_config({"events": {"fixed_windows_et": windows}})["events"]["fixed_windows_et"] == windows


@pytest.mark.parametrize("text", ["ab:cd", "08:2O", "O8:25", "99:99", "08:60", "24:00", "-1:00", "8:25", "08-25",
                                  "08:25 ", " 08:25", "08:25\n", "08:25:00", "\uff10\uff18:25", "", 825, None, 8.25],
                         ids=repr)
def test_fixed_windows_reject_text_that_is_not_a_clock_time(text):
    """These windows are the fail-closed fallback that blocks entries around US releases when no
    calendar is known (spec 6.5); a typo such as a letter O must not load and leave events.py a window
    it cannot read (revision 2.1: settings reject typos)."""
    rejected({"events": {"fixed_windows_et": [[text, "08:50"]]}}, "perps setting events.fixed_windows_et must hold")


@pytest.mark.parametrize("end", ["24:01", "25:00", "99:99", "23:60", "8:50", "08:50:00"], ids=repr)
def test_a_fixed_window_end_must_be_a_clock_time_or_midnight(end):
    rejected({"events": {"fixed_windows_et": [["08:25", end]]}}, "perps setting events.fixed_windows_et must hold")


def test_a_fixed_window_may_end_at_midnight():
    """events.py reads "24:00" as the end of the day, so a window may run up to midnight (never start there)."""
    windows = [["23:00", "24:00"]]
    assert perps_section_config({"events": {"fixed_windows_et": windows}})["events"]["fixed_windows_et"] == windows


@pytest.mark.parametrize("window", [["09:00", "08:30"], ["09:00", "09:00"], ["23:59", "00:00"]], ids=repr)
def test_a_fixed_window_must_start_before_it_ends(window):
    rejected({"events": {"fixed_windows_et": [window]}}, "perps setting events.fixed_windows_et", "start before")


@pytest.mark.parametrize("window", [["08:25"], ["08:25", "08:50", "09:00"], "08:25", ("08:25", "08:50"), None],
                         ids=repr)
def test_a_fixed_window_is_a_pair(window):
    rejected({"events": {"fixed_windows_et": [window]}}, "perps setting events.fixed_windows_et must hold")


def test_fixed_windows_cannot_be_switched_off():
    """An empty list would leave no blackout at all when the calendar is missing (rule 2: fail closed)."""
    rejected({"events": {"fixed_windows_et": []}}, "perps setting events.fixed_windows_et must be a non-empty list")


# --- regime and strategy bounds -----------------------------------------------------------------------

@pytest.mark.parametrize("regime", [{"chop_er": 0.30}, {"chop_er": 0.45}, {"trend_er": 0.15}, {"trend_er": 0.1},
                                    {"trend_er": 0.0, "chop_er": 0.0}], ids=repr)
def test_chop_must_sit_below_trend_in_efficiency(regime):
    """With chop_er at or above trend_er one efficiency ratio would read as chop and as trend at once."""
    rejected({"regime": regime}, "perps setting regime.chop_er must be below regime.trend_er")


def test_chop_just_below_trend_loads():
    rcfg = perps_section_config({"regime": {"chop_er": 0.29, "trend_er": 0.3}})["regime"]
    assert (rcfg["chop_er"], rcfg["trend_er"]) == (0.29, 0.3)


@pytest.mark.parametrize("hours", [0.5, 1, 4, 23.5, 24], ids=repr)
def test_breakout_lookback_takes_up_to_a_day(hours):
    scfg = perps_section_config({"strategy": {"breakout_lookback_h": hours}})["strategy"]
    assert scfg["breakout_lookback_h"] == hours


@pytest.mark.parametrize("hours, words", [(24.5, "must be <= 24"), (48, "must be <= 24"), (0, "must be > 0"),
                                          (-1, "must be > 0"), ("4", "must be a finite number")], ids=repr)
def test_breakout_lookback_beyond_the_kept_history_is_refused(hours, words):
    """With 1m decision bars a lookback past 24 h needs more closed bars than the 1m store keeps (1500)."""
    rejected({"strategy": {"breakout_lookback_h": hours}}, f"perps setting strategy.breakout_lookback_h {words}")


def test_a_section_set_to_null_inside_a_book_keeps_its_registered_overrides():
    pcfg = perps_section_config({"variants": {"night": {"strategy": None}, "conviction": {"risk": None},
                                              "scale": {"exits": None}}})
    assert variant_config(pcfg, "night")["strategy"]["hours_pt"] == [0, 4]
    assert variant_config(pcfg, "conviction")["risk"]["risk_by_score"] == [[60, 10.0], [72, 15.0], [84, 25.0]]
    assert variant_config(pcfg, "scale")["exits"]["partial_at"] == "level"


# --- the repository's config.yaml ---------------------------------------------------------------------

def leaves(d: dict, path: tuple = ()):
    """(path, value) for every value under d that is not itself a mapping. An empty mapping sets
    nothing (merge keeps every default under it), so it yields nothing."""
    for key, value in d.items():
        if isinstance(value, dict):
            yield from leaves(value, path + (key,))
        else:
            yield path + (key,), value


def assert_settings_in_force(raw: dict, pcfg: dict) -> None:
    """Every value a perps section sets is the value in force (a removed book is gone)."""
    for path, value in leaves(raw):
        if path[0] == "variants" and len(path) == 2 and value is False:
            assert path[1] not in pcfg["variants"]
        elif value is not None:
            assert dig(pcfg, path) == value, ".".join(map(str, path))


def test_the_settings_check_ignores_mappings_that_set_nothing():
    """An empty mapping sets nothing: merge keeps every default (and a book's registered overrides)
    under it, so it is not a value config.yaml asks for."""
    raw = {"costs": {}, "variants": {"night": {}, "ride": False}, "report": {"meme_watchlist": {}},
           "risk": {"margin_usd": 50.0}}
    assert_settings_in_force(raw, perps_section_config(copy.deepcopy(raw)))


# --- the "follow the buyers" account ----------------------------------------------------------------

def test_the_flow_account_ships_switched_off():
    assert perps_section_config(None)["flow"]["enabled"] is False
    assert perps_section_config({"flow": {"enabled": True}})["flow"]["gross"] == 2.0


@pytest.mark.parametrize("key, value", [
    ("enabled", 1), ("starting_equity", 0), ("refill_below_usd", -1), ("refill_usd", 0), ("gross", 0), ("gross", 6),
    ("longs", 0), ("longs", 2.5), ("shorts", 51), ("top", 29), ("enter", 0), ("enter", 0.5), ("leave", 0.6),
    ("size_range", 0.5), ("cut_back", 1.0), ("min_age_days", 29), ("min_age_days", 61), ("min_day_usd", -1),
    ("min_trade_usd", 0), ("hour_utc", 11), ("hour_utc", 24), ("hour_utc", 15.5), ("stale_days", 1),
    ("stale_days", 31), ("short_profit", -0.1), ("short_profit", 1), ("short_profit", True),
    ("short_rest_days", -1), ("short_rest_days", 2.5), ("short_rest_days", 31), ("typo", 1)], ids=str)
def test_flow_settings_that_make_no_sense_are_refused(key, value):
    rejected({"flow": {key: value}}, "flow", key)


def test_the_flow_account_may_take_no_profit_of_shorts_and_let_no_coin_rest():
    flow = perps_section_config({"flow": {"short_profit": 0, "short_rest_days": 0}})["flow"]
    assert (flow["short_profit"], flow["short_rest_days"]) == (0, 0)


def test_a_coin_must_not_leave_the_flow_account_before_it_may_enter():
    rejected({"flow": {"enter": 0.2, "leave": 0.1}}, "flow.leave", "flow.enter")


def test_the_flow_account_is_topped_up_below_its_start_only():
    rejected({"flow": {"starting_equity": 2500, "refill_below_usd": 2500}}, "flow.refill_below_usd", "starting_equity")


def test_no_book_may_take_the_flow_accounts_name():
    rejected({"variants": {"flow": {}}}, "flow")


def test_the_perps_section_of_config_yaml_loads():
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert "perps" in raw
    pcfg = perps_config(raw)
    assert pcfg == perps_section_config(copy.deepcopy(raw["perps"]))
    assert isinstance(pcfg["enabled"], bool)
    if isinstance(raw["perps"], dict):
        assert_settings_in_force(raw["perps"], pcfg)
