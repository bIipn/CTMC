"""The long-hold study (research/long_hold.py) and the desk's long-hold books state the same rules.

The study needs pandas, which the bot does not use: these tests are skipped where it is not installed (the
bot's image and CI install requirements.txt only). vectorbt is not needed here: the study imports it only
for its grid.
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
np = pytest.importorskip("numpy")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research"))
import long_hold as lh  # noqa: E402

from ctmc.perps import indicators  # noqa: E402
from ctmc.perps.config import perps_section_config, variant_config  # noqa: E402
from ctmc.perps.models import SWING_TFS  # noqa: E402

PCFG = perps_section_config(None)


def hourly(closes: list[float], start: str = "2026-01-05 00:00") -> pd.DataFrame:
    """Hourly bars that open at the close before them, with a 0.25 wick on each side."""
    opens = [closes[0]] + closes[:-1]
    idx = pd.date_range(pd.Timestamp(start, tz="UTC"), periods=len(closes), freq="1h")
    return pd.DataFrame({"o": opens, "h": [max(o, c) + 0.25 for o, c in zip(opens, closes)],
                         "l": [min(o, c) - 0.25 for o, c in zip(opens, closes)], "c": closes, "v": 1.0}, index=idx)


def test_the_study_has_one_rule_for_each_long_hold_book_and_it_is_the_books_own():
    assert list(lh.BOOK_RULES) == list(SWING_TFS)
    for kind, rule in lh.BOOK_RULES.items():
        book = variant_config(PCFG, kind)
        assert rule["tf"] == SWING_TFS[kind] == book["exits"]["trail_tf"] == book["strategy"]["stop_basis"]
        assert rule["n"] == PCFG["strategy"][f"{kind}_lookback"]
        assert rule["k"] == PCFG["strategy"][f"{kind}_stop_atr"]
        assert rule["m"] == book["exits"]["trail_atr_mult"] and rule["floor_r"] == book["exits"]["min_trail_r"]
        assert rule["filt"] == "none" and book["strategy"]["min_score"] == 0      # no filter in either
        assert rule["atr_n"] == inspect.signature(indicators.atr).parameters["period"].default
        risk = book["risk"]
        assert (lh.BOOK["margin"], list(lh.BOOK["ladder"]), lh.BOOK["max_loss"], lh.BOOK["max_open"],
                lh.BOOK["max_same"], lh.BOOK["equity"], lh.BOOK["liq_buffer"]) == (
            risk["margin_usd"], risk["leverage_ladder"], risk["max_loss_usd"], risk["max_open_positions"],
            risk["max_same_direction"], risk["starting_equity"], risk["liq_buffer"])


def test_one_hour_bars_are_the_hourly_bars_themselves():
    h = hourly([100.0 + 0.1 * i for i in range(30)])
    b = lh.tf_bars(h, "1h")
    assert b.index.equals(h.index)
    assert (b[list("ohlc")].to_numpy() == h[list("ohlc")].to_numpy()).all()
    assert len(lh.tf_bars(h, "4h")) == 7                 # 30 hours from midnight: seven complete 4h bars


def test_a_1h_signal_sits_on_the_hour_whose_close_beats_the_120_before_it():
    closes = [100.0 + 0.2 * ((i * 7) % 5 - 2) for i in range(200)]      # sideways between 99.6 and 100.4
    closes += [101.5, 101.0, 97.0]                                      # up through the highs, back, down through the lows
    h = hourly(closes)
    long, short, atr = lh.signals(h, "1h", 120, "none", None, 14)
    assert np.flatnonzero(long).tolist() == [200] and np.flatnonzero(short).tolist() == [202]
    assert h["c"].iloc[200] > h["h"].iloc[80:200].max() and h["c"].iloc[201] <= h["h"].iloc[81:201].max()
    # the ATR at the signal is the one that hour's close completes: nothing later is in it
    again = lh.signals(h.iloc[:201], "1h", 120, "none", None, 14)[2]
    assert atr[200] == again[200] > 0


def test_a_shorter_window_fires_where_the_longer_one_does_not():
    closes = [100.0] * 150 + [103.0] + [100.0] * 104 + [102.0] + [100.0] * 4     # 102 comes 105 hours after 103
    h = hourly(closes)
    # the hour at 102 beats the 100 hours before it, and not the 120 before it: the 103 is still in that window
    assert np.flatnonzero(lh.signals(h, "1h", 100, "none", None, 14)[0]).tolist() == [150, 255]
    assert np.flatnonzero(lh.signals(h, "1h", 120, "none", None, 14)[0]).tolist() == [150]


def test_the_book_option_names_a_long_hold_book(monkeypatch, tmp_path, capsys):
    seen = {}

    def fake_portfolio(frames, tf, n, filt, k, m, **kw):
        seen.update(tf=tf, n=n, filt=filt, k=k, m=m, **kw)
        raise SystemExit("stop here")

    monkeypatch.setattr(lh, "load", lambda *a, **k: {})
    monkeypatch.setattr(lh, "portfolio", fake_portfolio)
    for argv, want in ((["--book"], "swing"), (["--book", "swing"], "swing"), (["--book", "swing1h"], "swing1h")):
        seen.clear()
        monkeypatch.setattr(sys, "argv", ["long_hold.py", "--out", str(tmp_path), "--no-fetch", *argv])
        with pytest.raises(SystemExit, match="stop here"):
            lh.main()
        assert seen == lh.BOOK_RULES[want]
    monkeypatch.setattr(sys, "argv", ["long_hold.py", "--out", str(tmp_path), "--no-fetch", "--book", "swing2h"])
    with pytest.raises(SystemExit):
        lh.main()
    assert "invalid choice" in capsys.readouterr().err
