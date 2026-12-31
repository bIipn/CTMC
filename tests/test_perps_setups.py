"""The archive of old trading setups (setups/): every file still loads, so any of them can be run again."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from ctmc.perps.config import PERPS_DEFAULTS, perps_config, variant_config

ROOT = Path(__file__).resolve().parent.parent
FILES = sorted((ROOT / "setups").glob("*.yaml"))


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.stem)
def test_an_archived_setup_loads_names_its_coins_and_is_listed(path):
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["perps"]["symbols"]
    variant_config(perps_config(raw), "base")
    assert path.name in (ROOT / "setups" / "README.md").read_text(encoding="utf-8")


def test_the_research_request_names_files_that_exist():
    req = json.loads((ROOT / "research" / "perps-request.json").read_text(encoding="utf-8"))
    assert FILES and all((ROOT / f).is_file() for f in req["setups"])


def test_the_shipped_setup_gives_trades_room_and_goes_back_in():
    p = perps_config(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")))
    old = perps_config(yaml.safe_load((ROOT / "setups" / "02-one-minute.yaml").read_text(encoding="utf-8")))
    assert p["strategy"]["stop_min_atr"] > old["strategy"]["stop_min_atr"]
    assert p["exits"]["trail_atr_mult"] > old["exits"]["trail_atr_mult"]
    assert p["risk"]["reentry_max"] == 2 and old["risk"]["reentry_max"] == 0
    holds = {b: variant_config(p, b)["exits"]["max_hold_trailing_h"] for b in ("quick", "base", "ride")}
    assert holds["quick"] < holds["base"] < holds["ride"]
    base, loose = (variant_config(p, b)["strategy"] for b in ("base", "loose"))
    assert loose["min_score"] < base["min_score"]


def test_the_shipped_setup_runs_both_long_hold_books_as_registered_and_sends_their_trades():
    p = perps_config(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")))
    assert p["alerts"]["trade_books"] == ["base", "swing", "swing1h"]  # Telegram gets all three books' trades
    for name in ("swing", "swing1h"):
        book = variant_config(p, name)
        for section, pinned in PERPS_DEFAULTS["variants"][name].items():     # nothing base sets reaches it
            assert {key: book[section][key] for key in pinned} == pinned, (name, section)
        assert book["risk"]["refill_below_usd"] == 850.0               # the paper refill is the one shared rule
    strategy = p["strategy"]                                           # the signals are the ones that were studied
    assert (strategy["swing_lookback"], strategy["swing_stop_atr"]) == (30, 3.0)
    assert (strategy["swing1h_lookback"], strategy["swing1h_stop_atr"]) == (120, 3.0)
    assert variant_config(p, "base")["exits"]["max_hold_trailing_h"] == 96   # the intraday book is setup 04's


def test_setup_05_is_archived_as_it_shipped_with_the_4h_long_hold_book_alone():
    old = perps_config(yaml.safe_load((ROOT / "setups" / "05-long-hold.yaml").read_text(encoding="utf-8")))
    new = perps_config(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")))
    assert old["alerts"]["trade_books"] == ["base", "swing"]
    for section in ("strategy", "risk", "exits"):                      # setup 06 changed no intraday setting
        assert variant_config(old, "base")[section] == variant_config(new, "base")[section], section


def test_the_shipped_setup_is_named_as_on_the_setups_page_and_lets_every_book_trade():
    p = perps_config(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")))
    readme = (ROOT / "setups" / "README.md").read_text(encoding="utf-8")
    assert p["setup"] and f"### {p['setup']}\n" in readme               # Telegram names the setup as the page does
    assert p["open_books"] is None                                     # the short-term books trade beside the long holds


def _settings(name):
    """One setups file, or the shipped config.yaml, as the bot reads it; the pinned coins of an archive left out."""
    path = ROOT / "config.yaml" if name == "config.yaml" else ROOT / "setups" / name
    return {k: v for k, v in perps_config(yaml.safe_load(path.read_text(encoding="utf-8"))).items() if k != "symbols"}


def test_setup_07_adds_the_buyers_account_as_tested_and_changes_nothing_else():
    old, new = _settings("06-two-speeds.yaml"), _settings("07-follow-the-buyers.yaml")
    assert new["flow"] == PERPS_DEFAULTS["flow"] | {"enabled": True}       # the settings of the replay
    assert old["flow"] == PERPS_DEFAULTS["flow"]                           # off
    assert (old["setup"], new["setup"]) == ("06 · Two speeds", "07 · Follow the buyers")
    assert old | {"setup": new["setup"], "flow": new["flow"]} == new


def test_setup_08_lets_only_the_base_book_follow_the_4h_long_holds_and_changes_no_other_rule():
    old, new = _settings("07-follow-the-buyers.yaml"), _settings("config.yaml")
    assert (old["guides"], new["guides"]) == ({}, {"base": "swing"})       # the 14 comparison books stay on their own
    assert (old["setup"], new["setup"]) == ("07 · Follow the buyers", "08 · With the trend")
    assert old | {"setup": new["setup"], "guides": new["guides"], "fresh_start": new["fresh_start"]} == new


def test_setup_08_starts_from_a_clean_record():
    """`fresh_start` is no trading rule: once, at the first start under its value, the desk puts the record so
    far away and every account begins again at its starting money (fresh.py)."""
    assert _settings("config.yaml")["fresh_start"] == "08"
