"""research/perps_sweep.py: a candidate may name the book it runs (the base book otherwise), and every run
saves its closed trades beside its summary, so a book's trades in the bot can be laid beside a study of the
same rules. Offline: the synthetic history and the scripted strategy of test_perps_backtest."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

import test_perps_backtest as T
from ctmc.perps import backtest
from ctmc.perps.config import merge, perps_section_config

ROOT = Path(__file__).resolve().parent.parent
DAY = T._utc(2025, 3, 6)
SPAN = "2025-03-06:2025-03-07"


def _script():
    spec = importlib.util.spec_from_file_location("perps_sweep", ROOT / "research" / "perps_sweep.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sweep = _script()


def test_book_beside_a_candidates_settings_names_its_book_and_is_not_a_setting():
    picks = {"shipped": None, "long_hold": {"book": "swing", "decision_tf": "15m"}}
    assert sweep.candidates(picks) == [("shipped", "base", {}), ("long_hold", "swing", {"decision_tf": "15m"})]


def test_every_candidate_in_the_repo_loads_over_the_shipped_settings_and_names_a_registered_book():
    base = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))["perps"]
    picks = yaml.safe_load((ROOT / "research" / "candidates.yaml").read_text(encoding="utf-8"))
    assert picks
    for name, book, over in sweep.candidates(picks):
        assert book in perps_section_config(merge(base, over))["variants"], name


def test_a_candidate_runs_the_book_it_names_and_its_trades_are_saved(tmp_path, monkeypatch):
    root, out = tmp_path / "history", tmp_path / "out"
    T.write_history(root, symbols=("BTC",), start=DAY, end=DAY + 86400, warmup=T.WARMUP)
    monkeypatch.setattr(T.ScriptedStrategy, "FIRE", {DAY + 2 * T.STEP: ("BTC",)})   # one long pullback setup
    monkeypatch.setattr(T.ScriptedStrategy, "seen", [])
    monkeypatch.setattr(backtest, "Strategy", T.ScriptedStrategy)
    section = {"symbols": ["BTC"], "backtest": {"warmup_days": T.WARMUP}}

    rows = {name: sweep.one((str(root), SPAN, name, section, ["BTC"], book, str(out)))
            for name, book in (("shipped", "base"), ("long_hold", "swing"), ("ride", "ride"))}

    assert {name: r["book"] for name, r in rows.items()} == {"shipped": "base", "long_hold": "swing", "ride": "ride"}
    # the long-hold book does not trade pullbacks; the two others take the setup
    assert (rows["shipped"]["trades"], rows["long_hold"]["trades"], rows["ride"]["trades"]) == (1, 0, 1)
    saved = {name: json.loads((out / f"trades-{name}-2025-03-06.json").read_text(encoding="utf-8")) for name in rows}
    assert saved["long_hold"] == []
    for name, book in (("shipped", "base"), ("ride", "ride")):
        (t,) = saved[name]
        assert (t["book"], t["symbol"], t["side"], t["kind"]) == (book, "BTC", "long", "pullback")
        assert t["opened"] == "2025-03-06T00:10Z" and t["closed"] > t["opened"]
        assert t["net"] == pytest.approx(rows[name]["net"])


def test_a_candidate_that_names_an_unknown_book_stops_the_sweep_before_anything_runs(tmp_path, monkeypatch):
    picks = tmp_path / "candidates.yaml"
    picks.write_text("typo: {book: swnig}\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["perps_sweep.py", "--data", str(tmp_path / "history"), "--spans", SPAN,
                                      "--candidates", str(picks), "--out", str(tmp_path / "out")])
    with pytest.raises(SystemExit) as stop:
        sweep.main()
    assert "swnig" in str(stop.value) and "typo" in str(stop.value)
    assert not (tmp_path / "out" / "sweep.json").exists()


def test_the_table_names_the_book_of_a_candidate_that_does_not_run_the_base_book():
    row = {"span": SPAN, "name": "long_hold", "book": "swing", "trades": 0}
    assert "long_hold (swing)" in sweep.table([row])
    assert "(base)" not in sweep.table([dict(row, book="base")])
