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


def test_the_shipped_setup_runs_the_long_hold_book_as_registered_and_sends_its_trades():
    p = perps_config(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")))
    assert p["alerts"]["trade_books"] == ["base", "swing"]            # Telegram gets both books' trades
    swing = variant_config(p, "swing")
    for section, pinned in PERPS_DEFAULTS["variants"]["swing"].items():      # nothing base sets reaches it
        assert {key: swing[section][key] for key in pinned} == pinned, section
    assert swing["risk"]["refill_below_usd"] == 850.0                  # the paper refill is the one shared rule
    assert variant_config(p, "base")["exits"]["max_hold_trailing_h"] == 96   # the intraday book is setup 04's
