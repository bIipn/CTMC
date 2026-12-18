"""events.py: the economic calendar - classification, the static file, windows and the fixed-window fallback.

Pure apart from load_calendar's one file read, so nothing here touches the network or the clock:
times are built from wall-clock New York or UTC dates, live rows look like NewsMonitor.upcoming()
(docs/PERPS_SPEC.md 6.15) and every file lives under tmp_path. The release times are made-up schedule
examples, not owner data.

At the default settings (spec 6.5): FOMC [30, 90] minutes, CPI / NFP / PCE [30, 30], PPI and other
[15, 15]; fixed windows on weekdays 08:25-08:50 and 13:55-14:45 New York time.
"""
from __future__ import annotations

import copy
import json
import logging
import random
import unicodedata
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from ctmc.perps import events
from ctmc.perps.config import perps_section_config
from ctmc.perps.events import REAL_SOURCES, EventCalendar, classify, load_calendar
from ctmc.perps.models import EVENT_KINDS

NY = ZoneInfo("America/New_York")
M, H = 60, 3600
KEYS = {"blackout", "next_title", "next_ts", "minutes_to_next", "kind", "source"}
ECFG = perps_section_config({})["events"]
MORNING = "US data window 08:25-08:50 New York time (no calendar)"


def utc(y, mo, d, h=0, mi=0, s=0) -> float:
    return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp()


def et(y, mo, d, h=0, mi=0, s=0) -> float:
    """Epoch seconds of a New York wall-clock time (EST or EDT, whichever applies that day)."""
    return datetime(y, mo, d, h, mi, s, tzinfo=NY).timestamp()


def ecfg(**over) -> dict:
    """The events section with overrides, validated by config the way the engine gets it."""
    return perps_section_config({"events": over})["events"]


def ev(title, ts, kind=None, impact="High") -> dict:
    """One row the way NewsMonitor.upcoming() returns it."""
    row = {"title": title, "ts": ts, "impact": impact}
    if kind is not None:
        row["kind"] = kind
    return row


def nothing(source: str) -> dict:
    return {"blackout": False, "next_title": None, "next_ts": None, "minutes_to_next": None, "kind": None,
            "source": source}


CPI_JAN = et(2026, 1, 13, 8, 30)            # Tuesday 13 January, EST: 13:30 UTC
FOMC_JAN = et(2026, 1, 28, 14, 0)           # Wednesday 28 January, EST: 19:00 UTC
STATIC_JAN = [                              # the file spans 9-30 January (all inside one stretch)
    {"ts": et(2026, 1, 9, 8, 30), "kind": "NFP", "title": "Employment Situation"},
    {"ts": CPI_JAN, "kind": "CPI", "title": "CPI m/m"},
    {"ts": et(2026, 1, 14, 8, 30), "kind": "PPI", "title": "PPI m/m"},
    {"ts": FOMC_JAN, "kind": "FOMC", "title": "FOMC Statement"},
    {"ts": et(2026, 1, 30, 8, 30), "kind": "PCE", "title": "Core PCE Price Index m/m"},
]
STATIC_JUL = [                              # EDT: New York midnight is 04:00 UTC
    {"ts": et(2026, 7, 2, 8, 30), "kind": "NFP", "title": "Non-Farm Employment Change"},
    {"ts": et(2026, 7, 14, 8, 30), "kind": "CPI", "title": "CPI m/m"},
    {"ts": et(2026, 7, 29, 14, 0), "kind": "FOMC", "title": "Federal Funds Rate"},
    {"ts": et(2026, 7, 31, 8, 30), "kind": "PCE", "title": "Core PCE Price Index m/m"},
]


# --- classify ----------------------------------------------------------------------------------

@pytest.mark.parametrize("title, kind", [
    # the titles Forex Factory uses for the high-impact USD releases
    ("FOMC Statement", "FOMC"),
    ("Federal Funds Rate", "FOMC"),
    ("FOMC Press Conference", "FOMC"),
    ("Core CPI m/m", "CPI"),
    ("CPI y/y", "CPI"),
    ("Non-Farm Employment Change", "NFP"),
    ("Core PCE Price Index m/m", "PCE"),
    ("PPI m/m", "PPI"),
    ("Unemployment Claims", "other"),
    # more of the same family
    ("FOMC Economic Projections", "FOMC"),
    ("FOMC Meeting Minutes", "FOMC"),          # names the FOMC: its window, the conservative choice
    ("Fed Interest Rate Decision", "FOMC"),
    ("Fed Funds Rate", "FOMC"),
    ("Core CPI y/y", "CPI"),
    ("Consumer Price Index", "CPI"),
    ("Nonfarm Payrolls", "NFP"),
    ("Non Farm Payrolls", "NFP"),
    ("Employment Situation", "NFP"),
    ("PCE Price Index y/y", "PCE"),
    ("Personal Consumption Expenditures", "PCE"),
    ("Core PPI m/m", "PPI"),
    ("Producer Price Index", "PPI"),
    # high-impact releases with no kind of their own
    ("Retail Sales m/m", "other"),
    ("Advance GDP q/q", "other"),
    ("ISM Manufacturing PMI", "other"),
    ("Prelim UoM Consumer Sentiment", "other"),
    ("Fed Chair Powell Speaks", "other"),
    ("Unemployment Rate", "other"),
    ("Average Hourly Earnings m/m", "other"),
    ("ADP Non-Farm Employment Change", "other"),    # the private ADP count is not the BLS payrolls
    ("Prelim Nonfarm Productivity q/q", "other"),   # non-farm, but not payrolls
])
def test_classify_forex_factory_titles(title, kind):
    assert classify(title) == kind


@pytest.mark.parametrize("title, kind", [
    ("fomc statement", "FOMC"), ("FEDERAL FUNDS RATE", "FOMC"), ("CORE cpi M/M", "CPI"),
    ("non-farm EMPLOYMENT change", "NFP"), ("core pce price index m/m", "PCE"), ("ppi M/M", "PPI"),
])
def test_classify_ignores_case(title, kind):
    assert classify(title) == kind


@pytest.mark.parametrize("title", [
    "CPIF y/y",              # Sweden's CPIF is not US CPI
    "SPPI y/y",              # Japan's services PPI
    "Misstatement Review",   # "statement" only as a whole word
    "Ipcel Index",
    "NFPX Survey",
])
def test_classify_matches_whole_words_only(title):
    assert classify(title) == "other"


@pytest.mark.parametrize("title", [None, "", "   ", 42, 3.5, b"CPI m/m", ["CPI"], {"title": "CPI"}])
def test_classify_unknown_input_is_other(title):
    assert classify(title) == "other"


def test_classify_reads_through_control_characters():
    assert classify("Core\nCPI\tm/m") == "CPI"
    assert classify("Non-Farm\x00Employment Change") == "NFP"
    assert classify("\u202eFOMC Statement\u200b") == "FOMC"
    assert classify("CPI m/m " + "x" * 300) == "CPI"


def test_classify_always_answers_with_an_event_kind():
    rng = random.Random(5)
    alphabet = "abcdefCPIFOMNHpcefomn -/\x00\x1b\n\u202e\u00e9"
    for _ in range(300):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        assert classify(text) in EVENT_KINDS


# --- load_calendar -----------------------------------------------------------------------------

CSV_OK = (
    "ts_utc,kind,title\n"
    "2026-01-13T13:30:00Z,CPI,CPI m/m\n"
    "2026-01-09T13:30:00+00:00,NFP,Non-Farm Employment Change\n"
    "2026-01-28 19:00:00,FOMC,FOMC Statement\n"                  # no offset: the column is UTC
    "2026-01-30T08:30:00-05:00,PCE,Core PCE Price Index m/m\n"   # an explicit offset is converted
    "2026-01-14T13:30:00.000Z,PPI,\"PPI m/m, final demand\"\n"
)


def write(tmp_path, text: str, name: str = "us_events.csv"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_load_calendar_reads_iso_utc_rows_in_time_order(tmp_path):
    got = load_calendar(write(tmp_path, CSV_OK))
    assert got == [
        {"ts": utc(2026, 1, 9, 13, 30), "kind": "NFP", "title": "Non-Farm Employment Change"},
        {"ts": utc(2026, 1, 13, 13, 30), "kind": "CPI", "title": "CPI m/m"},
        {"ts": utc(2026, 1, 14, 13, 30), "kind": "PPI", "title": "PPI m/m, final demand"},
        {"ts": utc(2026, 1, 28, 19, 0), "kind": "FOMC", "title": "FOMC Statement"},
        {"ts": utc(2026, 1, 30, 13, 30), "kind": "PCE", "title": "Core PCE Price Index m/m"},
    ]
    assert all(type(row["ts"]) is float for row in got)
    json.dumps(got)                                                   # plain data


def test_load_calendar_missing_file_is_empty(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="ctmc.perps.events")
    assert load_calendar(tmp_path / "us_events.csv") == []
    assert load_calendar(str(tmp_path / "nope" / "us_events.csv")) == []
    assert load_calendar(None) == []
    assert not caplog.records                                         # the file is optional: no warning


def test_load_calendar_accepts_a_str_path(tmp_path):
    assert len(load_calendar(str(write(tmp_path, CSV_OK)))) == 5


def test_load_calendar_skips_malformed_rows(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="ctmc.perps.events")
    text = ("ts_utc,kind,title\n"
            "Tentative,CPI,CPI m/m\n"
            ",NFP,missing time\n"
            "2026-01-14,PPI,date only\n"
            "2026-02-30T13:30:00Z,PPI,no such day\n"
            "2026-01-14T13:30:00+25:00,PPI,no such offset\n"
            "1901-01-01T13:30:00Z,PPI,from another century\n"
            "2201-01-01T13:30:00Z,PPI,too far ahead\n"
            "nan,PPI,not a time\n"
            "1768311000,PPI,epoch seconds are not ISO\n"
            "\n"
            "2026-01-13T13:30:00Z,CPI,CPI m/m,an extra column\n"
            "2026-01-15T13:30:00Z\n")                              # a time alone is still a release
    got = load_calendar(write(tmp_path, text))
    assert got == [{"ts": utc(2026, 1, 13, 13, 30), "kind": "CPI", "title": "CPI m/m"},
                   {"ts": utc(2026, 1, 15, 13, 30), "kind": "other", "title": ""}]
    assert any("9 malformed" in r.getMessage() for r in caplog.records)


def test_load_calendar_keeps_a_known_kind_else_classifies_the_title(tmp_path):
    text = ("ts_utc,kind,title\n"
            "2026-02-11T13:30:00Z,cpi,lowercase kind\n"
            "2026-02-12T13:30:00Z,GDP,Advance GDP q/q\n"
            "2026-02-13T13:30:00Z,,Core PCE Price Index m/m\n"
            "2026-02-16T13:30:00Z,other,CPI m/m\n"
            "2026-02-17T13:30:00Z, FOMC ,Federal Funds Rate\n")
    assert [(row["kind"], row["title"]) for row in load_calendar(write(tmp_path, text))] == [
        ("CPI", "lowercase kind"), ("other", "Advance GDP q/q"), ("PCE", "Core PCE Price Index m/m"),
        ("other", "CPI m/m"), ("FOMC", "Federal Funds Rate")]


def test_load_calendar_cleans_titles(tmp_path):
    text = ("ts_utc,kind,title\n"
            "2026-01-13T13:30:00Z,CPI,\"CPI\x1b[31m m/m\u202e <b>hot</b>\n" + "x" * 400 + "\"\n"
            "2026-01-14T13:30:00Z,PPI,\"Core\nPPI\tm/m\"\n")
    first, second = load_calendar(write(tmp_path, text))
    assert len(first["title"]) == 200
    assert first["title"].startswith("CPI [31m m/m <b>hot</b> xxx")   # markup stays plain text
    assert not any(unicodedata.category(c)[0] == "C" for c in first["title"])
    assert second == {"ts": utc(2026, 1, 14, 13, 30), "kind": "PPI", "title": "Core PPI m/m"}


def test_load_calendar_header_spelling_bom_and_duplicates(tmp_path):
    text = ("\ufeff TS_UTC , Kind , Title \n"
            "2026-01-13T13:30:00Z,CPI,CPI m/m\n"
            "2026-01-13T13:30:00Z,CPI,CPI m/m\n")
    assert load_calendar(write(tmp_path, text)) == [{"ts": utc(2026, 1, 13, 13, 30), "kind": "CPI",
                                                     "title": "CPI m/m"}]


@pytest.mark.parametrize("text", ["", "ts_utc,kind,title\n", "time,kind,title\n2026-01-13T13:30:00Z,CPI,CPI m/m\n"])
def test_load_calendar_without_rows_or_a_time_column_is_empty(tmp_path, text):
    assert load_calendar(write(tmp_path, text)) == []


def test_load_calendar_unreadable_path_is_empty_with_a_warning(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="ctmc.perps.events")
    assert load_calendar(tmp_path) == []                              # a directory, not a file
    assert caplog.records


def test_load_calendar_survives_bad_bytes(tmp_path):
    path = tmp_path / "us_events.csv"
    path.write_bytes(b"ts_utc,kind,title\n2026-01-13T13:30:00Z,CPI,CPI m/m \xff\xfe\n")
    [row] = load_calendar(path)
    assert row["kind"] == "CPI" and row["title"].startswith("CPI m/m")


def test_load_calendar_reads_a_bounded_number_of_rows(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="ctmc.perps.events")
    monkeypatch.setattr(events, "_MAX_ROWS", 3)
    rows = "".join(f"2026-01-{day:02d}T13:30:00Z,CPI,CPI {day}\n" for day in range(5, 15))
    got = load_calendar(write(tmp_path, "ts_utc,kind,title\n" + rows))
    assert [row["title"] for row in got] == ["CPI 5", "CPI 6", "CPI 7"]
    assert caplog.records


# --- window ------------------------------------------------------------------------------------

def test_window_returns_before_and_after_minutes_per_kind():
    cal = EventCalendar(ECFG)
    assert cal.window("FOMC") == (30.0, 90.0)
    assert cal.window("CPI") == cal.window("NFP") == cal.window("PCE") == (30.0, 30.0)
    assert cal.window("PPI") == cal.window("other") == (15.0, 15.0)
    assert all(type(x) is float for kind in EVENT_KINDS for x in cal.window(kind))


def test_window_follows_the_settings():
    cal = EventCalendar(ecfg(windows_min={"CPI": [45, 20], "PPI": [60, 5]}))
    assert cal.window("CPI") == (45.0, 20.0)
    assert cal.window("FOMC") == (30.0, 90.0)
    assert cal.window("GDP") == (60.0, 90.0)              # unknown: the widest before and the widest after


def test_window_kind_ignores_case_and_spaces():
    cal = EventCalendar(ECFG)
    assert cal.window("fomc") == (30.0, 90.0)
    assert cal.window(" ppi ") == (15.0, 15.0)


@pytest.mark.parametrize("kind", ["GDP", "", None, 7, "FOMC Statement"])
def test_window_of_an_unknown_kind_is_the_widest(kind):
    assert EventCalendar(ECFG).window(kind) == (30.0, 90.0)


# --- state: the shape --------------------------------------------------------------------------

def test_state_always_returns_the_full_dict():
    cal = EventCalendar(ECFG, static=STATIC_JAN)
    times = [CPI_JAN - 2 * H, CPI_JAN, FOMC_JAN + 80 * M, et(2026, 1, 17, 12), et(2026, 1, 20, 8, 30),
             et(2026, 2, 10, 8, 30), et(2026, 2, 10, 20), et(2025, 12, 20, 9)]
    lives = [None, [], [ev("CPI m/m", CPI_JAN)], [ev("FOMC Statement", FOMC_JAN)]]
    seen = set()
    for now in times:
        for live in lives:
            st = cal.state(now, live)
            seen.add(st["source"])
            assert set(st) == KEYS
            assert type(st["blackout"]) is bool
            assert st["next_ts"] is None or type(st["next_ts"]) is float
            assert st["minutes_to_next"] is None or (type(st["minutes_to_next"]) is float and st["minutes_to_next"] >= 0)
            assert st["kind"] is None or st["kind"] in EVENT_KINDS
            assert (st["next_ts"] is None) == (st["next_title"] is None) == (st["minutes_to_next"] is None)
            if st["blackout"]:
                assert st["minutes_to_next"] == 0.0 and st["next_ts"] <= now
            elif st["next_ts"] is not None:
                assert st["next_ts"] > now and st["minutes_to_next"] == pytest.approx((st["next_ts"] - now) / 60)
            if st["source"] == "fixed_windows":
                assert st["kind"] is None
            else:
                assert (st["kind"] is None) == (st["next_ts"] is None)
            json.dumps(st)
    assert seen == {"forexfactory", "file", "fixed_windows"}


@pytest.mark.parametrize("now", [None, float("nan"), float("inf"), "1768311000", True])
def test_state_needs_a_finite_time(now):
    with pytest.raises(ValueError):
        EventCalendar(ECFG).state(now, [])


@pytest.mark.parametrize("now", [253402300799.0, 1e20])
def test_a_time_no_calendar_can_place_is_refused_plainly(now):
    # the last second of year 9999 (its next window would be in year 10000) and beyond: the same plain
    # ValueError, never an OverflowError
    with pytest.raises(ValueError):
        EventCalendar(ECFG).state(now, None)


# --- state: the live Forex Factory calendar ----------------------------------------------------

def test_live_empty_list_means_fresh_with_nothing_in_range():
    cal = EventCalendar(ECFG, static=STATIC_JAN)
    for now in (et(2026, 1, 13, 8, 30), FOMC_JAN + 10 * M, et(2026, 1, 17, 12)):
        assert cal.state(now, []) == nothing("forexfactory")     # neither the file nor a fixed window applies


def test_live_event_before_inside_and_after_its_window():
    cal = EventCalendar(ECFG)
    live = [ev("CPI m/m", CPI_JAN)]
    assert cal.state(CPI_JAN - 90 * M, live) == {"blackout": False, "next_title": "CPI m/m",
                                                 "next_ts": CPI_JAN - 30 * M, "minutes_to_next": 60.0,
                                                 "kind": "CPI", "source": "forexfactory"}
    edge = cal.state(CPI_JAN - 30 * M - 1, live)
    assert edge["blackout"] is False and edge["minutes_to_next"] == pytest.approx(1 / 60)
    for now in (CPI_JAN - 30 * M, CPI_JAN, CPI_JAN + 30 * M):     # both ends belong to the window
        assert cal.state(now, live) == {"blackout": True, "next_title": "CPI m/m", "next_ts": CPI_JAN - 30 * M,
                                        "minutes_to_next": 0.0, "kind": "CPI", "source": "forexfactory"}
    assert cal.state(CPI_JAN + 30 * M + 1, live) == nothing("forexfactory")


def test_fomc_after_window_keeps_the_blackout_for_90_minutes():
    cal = EventCalendar(ECFG)
    live = [ev("FOMC Statement", FOMC_JAN)]
    inside = cal.state(FOMC_JAN + 80 * M, live)
    assert inside == {"blackout": True, "next_title": "FOMC Statement", "next_ts": FOMC_JAN - 30 * M,
                      "minutes_to_next": 0.0, "kind": "FOMC", "source": "forexfactory"}
    assert cal.state(FOMC_JAN + 90 * M, live)["blackout"] is True          # the last second still counts
    assert cal.state(FOMC_JAN + 91 * M, live) == nothing("forexfactory")


def test_overlapping_windows_follow_the_earliest_start():
    presser = FOMC_JAN + 30 * M
    live = [ev("FOMC Press Conference", presser), ev("FOMC Statement", FOMC_JAN)]
    cal = EventCalendar(ECFG)
    before = cal.state(FOMC_JAN - 60 * M, live)
    assert before["next_title"] == "FOMC Statement" and before["minutes_to_next"] == 30.0
    both = cal.state(FOMC_JAN + 10 * M, live)                  # 14:10: inside both windows
    assert both["blackout"] and both["next_title"] == "FOMC Statement" and both["next_ts"] == FOMC_JAN - 30 * M
    late = cal.state(FOMC_JAN + 105 * M, live)                 # 15:45: the statement's window closed at 15:30
    assert late["blackout"] and late["next_title"] == "FOMC Press Conference"
    assert late["next_ts"] == presser - 30 * M and late["minutes_to_next"] == 0.0
    assert cal.state(presser + 91 * M, live) == nothing("forexfactory")


def test_the_next_window_is_the_one_that_starts_first():
    cal = EventCalendar(ECFG)
    ppi = et(2026, 1, 13, 8, 45)                               # PPI 08:30-09:00, CPI 08:00-09:00
    st = cal.state(et(2026, 1, 13, 7), [ev("PPI m/m", ppi), ev("CPI m/m", CPI_JAN)])
    assert st["next_title"] == "CPI m/m" and st["next_ts"] == CPI_JAN - 30 * M


def test_ties_on_the_start_go_to_the_later_end_then_the_kind_order_then_the_title():
    t = CPI_JAN
    longer = EventCalendar(ecfg(windows_min={"other": [30, 120]}))
    rows = [ev("CPI m/m", t), ev("Retail Sales m/m", t)]           # both start 08:00; other ends 10:30
    for live in (rows, rows[::-1]):
        assert longer.state(t - H, live)["next_title"] == "Retail Sales m/m"
    cal = EventCalendar(ECFG)
    rows = [ev("Advance GDP q/q", t), ev("PPI m/m", t)]            # same window: PPI before other
    for live in (rows, rows[::-1]):
        assert cal.state(t - H, live)["next_title"] == "PPI m/m"
        assert cal.state(t, live)["next_title"] == "PPI m/m"
    rows = [ev("Core CPI m/m", t), ev("CPI m/m", t)]               # same kind and window: by title
    for live in (rows, rows[::-1]):
        assert cal.state(t - H, live)["next_title"] == "CPI m/m"


def test_live_rows_without_a_known_kind_are_classified_by_title():
    t = et(2026, 1, 30, 8, 30)
    cal = EventCalendar(ECFG)
    for row in ({"title": "Core PCE Price Index m/m", "ts": t}, ev("Core PCE Price Index m/m", t, kind="GDP"),
                ev("Core PCE Price Index m/m", t, kind=7)):
        st = cal.state(t - H, [row])
        assert st["kind"] == "PCE" and st["next_ts"] == t - 30 * M
    assert cal.state(t - H, [ev("Personal income", t, kind="pce")])["kind"] == "PCE"   # a known kind, any case
    kept = cal.state(t - H, [ev("CPI m/m", t, kind="other")])                         # a valid kind is kept
    assert kept["kind"] == "other" and kept["next_ts"] == t - 15 * M


@pytest.mark.parametrize("bad", [
    {"title": "CPI m/m", "ts": float("nan")},
    {"title": "CPI m/m", "ts": float("inf")},
    {"title": "CPI m/m", "ts": None},
    {"title": "CPI m/m", "ts": True},
    {"title": "CPI m/m", "ts": "1768311000"},
    {"title": "CPI m/m"},
    "CPI m/m",
    None,
    ["CPI m/m", 1768311000],
])
def test_a_live_calendar_with_an_unreadable_row_also_applies_the_fallback(bad):
    good = ev("FOMC Statement", FOMC_JAN)
    st = EventCalendar(ECFG, static=STATIC_JAN).state(et(2026, 1, 13, 8, 10), [good, bad])
    assert st["source"] == "file" and st["blackout"] is True and st["kind"] == "CPI"
    st = EventCalendar(ECFG).state(et(2026, 1, 13, 8, 30), [bad])
    assert st["source"] == "fixed_windows" and st["blackout"] is True


def test_an_unreadable_live_row_keeps_the_readable_releases():
    """A row with no usable time must not throw away the rows that can be read. The fixed windows alone end
    at 14:45, so 15:00, inside the FOMC after-window the list does know, would open entries and lose the
    protection a known release gives open positions (rule 2: unknown never helps)."""
    cal = EventCalendar(ECFG)
    rows = [ev("FOMC Statement", FOMC_JAN), {"title": "junk"}]
    assert cal.state(FOMC_JAN + 60 * M, rows) == {"blackout": True, "next_title": "FOMC Statement",
                                                  "next_ts": FOMC_JAN - 30 * M, "minutes_to_next": 0.0,
                                                  "kind": "FOMC", "source": "forexfactory"}
    ahead = cal.state(FOMC_JAN - 3 * H, rows)              # 11:00: the real window (13:30) is named, not the guess
    assert ahead["source"] == "forexfactory" and ahead["blackout"] is False
    assert ahead["next_ts"] == FOMC_JAN - 30 * M and ahead["minutes_to_next"] == 150.0
    guess = cal.state(et(2026, 1, 29, 8, 30), rows)       # Thursday 08:30: only the fixed window covers it
    assert guess["source"] == "fixed_windows" and guess["blackout"] is True and guess["kind"] is None


def test_an_unreadable_live_row_never_blocks_less_than_either_side_alone():
    good = [ev("PPI m/m", et(2026, 1, 28, 8, 30)), ev("FOMC Statement", FOMC_JAN),
            ev("FOMC Press Conference", FOMC_JAN + 30 * M)]
    for static in (None, STATIC_JAN):
        cal = EventCalendar(ECFG, static=static)
        t = et(2026, 1, 27, 12)
        while t <= et(2026, 1, 29, 18):
            merged = cal.state(t, good + ["junk"])
            assert set(merged) == KEYS
            assert merged["blackout"] is (cal.state(t, good)["blackout"] or cal.state(t, None)["blackout"])
            if cal.state(t, good)["blackout"]:                 # a known release covers t: positions may act on it
                assert merged["source"] in REAL_SOURCES and merged["kind"] is not None
            t += 5 * M


@pytest.mark.parametrize("live", [{"title": "CPI m/m", "ts": CPI_JAN}, "[]", 0, 1.5, False])
def test_live_that_is_not_a_list_counts_as_unknown(live):
    st = EventCalendar(ECFG).state(et(2026, 1, 13, 8, 30), live)
    assert st["source"] == "fixed_windows" and st["blackout"] is True


def test_a_tuple_of_rows_counts_as_a_list():
    st = EventCalendar(ECFG).state(CPI_JAN - H, (ev("CPI m/m", CPI_JAN),))
    assert st["source"] == "forexfactory" and st["kind"] == "CPI"


def test_live_titles_are_cleaned_before_they_reach_the_owner():
    title = "CPI m/m\x1b[31m\u202e <b>hot</b>\n" + "x" * 400
    st = EventCalendar(ECFG).state(CPI_JAN - H, [ev(title, CPI_JAN)])
    assert len(st["next_title"]) == 200 and st["next_title"].startswith("CPI m/m [31m <b>hot</b> xxx")
    assert not any(unicodedata.category(c)[0] == "C" for c in st["next_title"])
    assert st["kind"] == "CPI"


def test_an_untitled_event_gets_a_plain_name():
    cal = EventCalendar(ECFG)
    assert cal.state(CPI_JAN - H, [ev("", CPI_JAN, kind="CPI")])["next_title"] == "CPI release"
    st = cal.state(CPI_JAN - H, [{"ts": CPI_JAN, "title": None}])
    assert st["next_title"] == "unnamed release" and st["kind"] == "other"


def test_every_event_given_is_a_window_whatever_its_impact_field():
    # NewsMonitor keeps only high-impact USD rows; the calendar never drops one it is given
    st = EventCalendar(ECFG).state(CPI_JAN, [ev("CPI m/m", CPI_JAN, impact="Medium")])
    assert st["blackout"] is True


def test_an_0830_release_keeps_its_wall_clock_window_in_january_and_july():
    jan, jul = CPI_JAN, et(2026, 7, 14, 8, 30)
    assert (jan, jul) == (utc(2026, 1, 13, 13, 30), utc(2026, 7, 14, 12, 30))     # EST, then EDT
    cal = EventCalendar(ECFG)
    for t in (jan, jul):
        st = cal.state(t - 45 * M, [ev("CPI m/m", t)])
        assert st["next_ts"] == t - 30 * M and st["minutes_to_next"] == 15.0
        assert cal.state(t, [ev("CPI m/m", t)])["blackout"] is True


def test_state_is_deterministic_and_keeps_no_live_rows_between_calls():
    rows = [ev("FOMC Statement", FOMC_JAN), ev("FOMC Press Conference", FOMC_JAN + 30 * M),
            ev("CPI m/m", CPI_JAN), ev("PPI m/m", et(2026, 1, 14, 8, 30)), ev("Retail Sales m/m", FOMC_JAN)]
    frozen = copy.deepcopy(rows)
    cal = EventCalendar(ECFG)
    now = FOMC_JAN + 10 * M
    first = cal.state(now, rows)
    rng = random.Random(11)
    for _ in range(20):
        shuffled = rows[:]
        rng.shuffle(shuffled)
        assert cal.state(now, shuffled) == first
    assert rows == frozen                                       # the caller's rows are not touched
    assert cal.state(now, []) == nothing("forexfactory")        # nothing remembered from earlier lists


# --- state: the static file --------------------------------------------------------------------

def test_file_events_apply_when_the_live_calendar_is_unknown():
    cal = EventCalendar(ECFG, static=STATIC_JAN)
    assert cal.state(et(2026, 1, 13, 7), None) == {"blackout": False, "next_title": "CPI m/m",
                                                   "next_ts": CPI_JAN - 30 * M, "minutes_to_next": 60.0,
                                                   "kind": "CPI", "source": "file"}
    inside = cal.state(FOMC_JAN + 60 * M, None)
    assert inside["blackout"] and inside["kind"] == "FOMC" and inside["source"] == "file"
    # a weekday morning without a release in the file: the file is the calendar, no fixed window
    quiet = cal.state(et(2026, 1, 20, 8, 30), None)
    assert quiet["blackout"] is False and quiet["source"] == "file" and quiet["next_title"] == "FOMC Statement"


def test_file_covers_the_first_event_day_to_the_end_of_the_last_event_day_in_winter():
    cal = EventCalendar(ECFG, static=STATIC_JAN)
    start, end = et(2026, 1, 9), et(2026, 1, 31)                # New York midnights: 05:00 UTC in winter
    assert (start, end) == (utc(2026, 1, 9, 5), utc(2026, 1, 31, 5))
    assert cal.state(start - 1, None)["source"] == "fixed_windows"
    assert cal.state(start, None)["source"] == "file"
    last_day = cal.state(et(2026, 1, 30, 12), None)             # after the last release, before midnight
    assert last_day == nothing("file")
    assert cal.state(end, None)["source"] == "file"             # both ends inclusive
    assert cal.state(end + 1, None)["source"] == "fixed_windows"


def test_file_covers_whole_new_york_days_in_summer():
    cal = EventCalendar(ECFG, static=STATIC_JUL)
    start, end = et(2026, 7, 2), et(2026, 8, 1)                 # 04:00 UTC in summer
    assert (start, end) == (utc(2026, 7, 2, 4), utc(2026, 8, 1, 4))
    assert cal.state(start - 1, None)["source"] == "fixed_windows"
    assert cal.state(start, None)["source"] == "file"
    assert cal.state(end, None)["source"] == "file"
    assert cal.state(end + 1, None)["source"] == "fixed_windows"
    cpi = cal.state(utc(2026, 7, 14, 12, 30), None)             # 08:30 EDT
    assert cpi["blackout"] and cpi["kind"] == "CPI" and cpi["next_ts"] == utc(2026, 7, 14, 12)


def test_file_coverage_stretches_over_windows_that_cross_midnight():
    early = et(2026, 1, 9, 0, 10)                               # CPI: the before-window starts 23:40 on the 8th
    late = et(2026, 1, 30, 23, 30)                              # FOMC: the after-window ends 01:00 on the 31st
    cal = EventCalendar(ECFG, static=[{"ts": early, "kind": "CPI", "title": "early release"},
                                      {"ts": late, "kind": "FOMC", "title": "late statement"}])
    assert cal.state(et(2026, 1, 8, 23, 40) - 1, None)["source"] == "fixed_windows"
    first = cal.state(et(2026, 1, 8, 23, 40), None)
    assert first["source"] == "file" and first["blackout"] and first["next_title"] == "early release"
    last = cal.state(et(2026, 1, 31, 1, 0), None)
    assert last["source"] == "file" and last["blackout"] and last["kind"] == "FOMC"
    assert cal.state(et(2026, 1, 31, 1, 0) + 1, None)["source"] == "fixed_windows"


def test_file_does_not_cover_a_silence_longer_than_35_days():
    static = STATIC_JAN + [{"ts": et(2026, 3, 11, 8, 30), "kind": "CPI", "title": "CPI m/m"}]   # 40 days later
    cal = EventCalendar(ECFG, static=static)
    gap = cal.state(et(2026, 2, 18, 8, 30), None)
    assert gap["source"] == "fixed_windows" and gap["blackout"] is True
    assert cal.state(et(2026, 3, 11, 7), None)["source"] == "file"
    # the last day before the silence names no release beyond it: the file may be missing some there
    assert cal.state(et(2026, 1, 30, 12), None) == nothing("file")


def test_a_silence_of_exactly_35_days_still_counts_as_covered():
    nfp, cpi_35, cpi_36 = et(2026, 1, 9, 8, 30), et(2026, 2, 13, 8, 30), et(2026, 2, 14, 8, 30)
    cal = EventCalendar(ECFG, static=[{"ts": nfp, "kind": "NFP", "title": "Employment Situation"},
                                      {"ts": cpi_35, "kind": "CPI", "title": "CPI m/m"}])
    st = cal.state(et(2026, 1, 27, 12), None)
    assert st["source"] == "file" and st["next_title"] == "CPI m/m" and st["next_ts"] == cpi_35 - 30 * M
    cal = EventCalendar(ECFG, static=[{"ts": nfp, "kind": "NFP", "title": "Employment Situation"},
                                      {"ts": cpi_36, "kind": "CPI", "title": "CPI m/m"}])
    assert cal.state(et(2026, 1, 27, 12), None)["source"] == "fixed_windows"


def test_a_stray_far_future_row_does_not_stretch_the_file_over_the_years_between():
    static = STATIC_JAN + [{"ts": et(2062, 1, 13, 8, 30), "kind": "CPI", "title": "CPI m/m"}]
    st = EventCalendar(ECFG, static=static).state(et(2030, 6, 12, 8, 30), None)    # a Wednesday morning
    assert st["source"] == "fixed_windows" and st["blackout"] is True


@pytest.mark.parametrize("static", [None, [], [{"ts": "soon", "kind": "CPI", "title": "CPI m/m"}],
                                    ["junk", None, {"title": "no time"}, {"ts": float("nan"), "kind": "CPI"}]])
def test_without_readable_file_events_the_fixed_windows_apply(static):
    st = EventCalendar(ECFG, static=static).state(CPI_JAN, None)
    assert st["source"] == "fixed_windows" and st["blackout"] is True


def test_unreadable_file_rows_are_skipped_and_the_rest_used():
    static = STATIC_JAN + ["junk", {"ts": None, "kind": "CPI", "title": "CPI m/m"}]
    st = EventCalendar(ECFG, static=static).state(et(2026, 1, 13, 7), None)
    assert st["source"] == "file" and st["kind"] == "CPI"


def test_file_rows_with_an_unknown_kind_are_classified_by_title():
    static = [{"ts": CPI_JAN, "kind": "GDP", "title": "Core CPI m/m"}, {"ts": FOMC_JAN, "title": "FOMC Statement"}]
    cal = EventCalendar(ECFG, static=static)
    st = cal.state(et(2026, 1, 13, 7), None)
    assert st["kind"] == "CPI" and st["next_ts"] == CPI_JAN - 30 * M
    assert cal.state(FOMC_JAN + 80 * M, None)["kind"] == "FOMC"


def test_a_loaded_file_feeds_the_calendar(tmp_path):
    path = write(tmp_path, CSV_OK)
    cal = EventCalendar(ECFG, static=load_calendar(path))
    st = cal.state(utc(2026, 1, 28, 20, 0), None)                # 15:00 EST, inside the FOMC window
    assert st["source"] == "file" and st["blackout"] and st["kind"] == "FOMC" and st["next_title"] == "FOMC Statement"


def test_the_calendar_copies_its_inputs():
    static, cfg = copy.deepcopy(STATIC_JAN), copy.deepcopy(ECFG)
    cal = EventCalendar(cfg, static=static)
    static.clear()
    cfg["windows_min"]["CPI"] = [0, 0]
    cfg["fixed_windows_et"].clear()
    st = cal.state(et(2026, 1, 13, 8, 10), None)
    assert st["source"] == "file" and st["kind"] == "CPI" and st["next_ts"] == CPI_JAN - 30 * M
    assert cal.state(et(2026, 2, 10, 8, 30), None)["blackout"] is True       # fixed windows kept as well


# --- state: the fixed windows ------------------------------------------------------------------

def test_fixed_windows_block_weekday_data_minutes_in_new_york_time():
    cal = EventCalendar(ECFG)
    assert cal.state(CPI_JAN, None) == {"blackout": True, "next_title": MORNING, "next_ts": et(2026, 1, 13, 8, 25),
                                        "minutes_to_next": 0.0, "kind": None, "source": "fixed_windows"}
    assert cal.state(et(2026, 1, 13, 8, 25), None)["blackout"] is True
    edge = cal.state(et(2026, 1, 13, 8, 25) - 1, None)
    assert edge["blackout"] is False and edge["minutes_to_next"] == pytest.approx(1 / 60)
    assert edge["next_title"] == MORNING
    assert cal.state(et(2026, 1, 13, 8, 50), None)["blackout"] is True       # both ends inclusive
    after = cal.state(et(2026, 1, 13, 8, 50) + 1, None)
    assert after["blackout"] is False and after["next_ts"] == et(2026, 1, 13, 13, 55)
    assert after["next_title"] == "US data window 13:55-14:45 New York time (no calendar)"
    assert cal.state(et(2026, 1, 13, 14), None)["blackout"] is True
    evening = cal.state(et(2026, 1, 13, 18), None)
    assert evening["blackout"] is False and evening["next_ts"] == et(2026, 1, 14, 8, 25)
    assert evening["minutes_to_next"] == 14 * 60 + 25


def test_fixed_window_follows_daylight_saving_0830_in_january_and_july():
    cal = EventCalendar(ECFG)
    assert cal.state(utc(2026, 1, 13, 13, 30), None)["blackout"] is True      # 08:30 EST
    assert cal.state(utc(2026, 1, 13, 12, 30), None)["blackout"] is False     # 07:30 EST
    assert cal.state(utc(2026, 1, 13, 13), None)["next_ts"] == utc(2026, 1, 13, 13, 25)
    assert cal.state(utc(2026, 7, 14, 12, 30), None)["blackout"] is True      # 08:30 EDT
    assert cal.state(utc(2026, 7, 14, 13, 30), None)["blackout"] is False     # 09:30 EDT
    assert cal.state(utc(2026, 7, 14, 12), None)["next_ts"] == utc(2026, 7, 14, 12, 25)


def test_fixed_windows_skip_weekends_but_not_holidays():
    cal = EventCalendar(ECFG)
    saturday = cal.state(et(2026, 1, 17, 8, 30), None)
    assert saturday["blackout"] is False and saturday["next_ts"] == et(2026, 1, 19, 8, 25)
    friday = cal.state(et(2026, 1, 16, 15), None)
    assert friday["next_ts"] == et(2026, 1, 19, 8, 25)
    assert friday["minutes_to_next"] == (et(2026, 1, 19, 8, 25) - et(2026, 1, 16, 15)) / 60
    assert cal.state(et(2026, 12, 25, 8, 30), None)["blackout"] is True      # no holiday list: still blocked


def test_fixed_windows_across_the_spring_change_2026():
    cal = EventCalendar(ECFG)
    assert cal.state(utc(2026, 3, 6, 13, 30), None)["blackout"] is True       # Fri 6 Mar 08:30 EST
    friday = cal.state(et(2026, 3, 6, 15), None)
    assert friday["next_ts"] == utc(2026, 3, 9, 12, 25)                        # Mon 9 Mar 08:25 EDT
    assert friday["minutes_to_next"] == 64 * 60 + 25                           # the weekend lost an hour
    assert cal.state(et(2026, 3, 8, 8, 30), None)["blackout"] is False        # Sunday 8 Mar, the change
    assert cal.state(utc(2026, 3, 9, 12, 30), None)["blackout"] is True        # Mon 08:30 EDT
    assert cal.state(utc(2026, 3, 9, 13, 30), None)["blackout"] is False       # Mon 09:30 EDT
    assert cal.state(utc(2026, 3, 9, 18), None)["blackout"] is True            # Mon 14:00 EDT


def test_fixed_windows_across_the_autumn_change_2026():
    cal = EventCalendar(ECFG)
    assert cal.state(utc(2026, 10, 30, 12, 30), None)["blackout"] is True     # Fri 30 Oct 08:30 EDT
    friday = cal.state(et(2026, 10, 30, 15), None)
    assert friday["next_ts"] == utc(2026, 11, 2, 13, 25)                       # Mon 2 Nov 08:25 EST
    assert friday["minutes_to_next"] == 66 * 60 + 25                           # the weekend gained an hour
    assert cal.state(et(2026, 11, 1, 8, 30), None)["blackout"] is False       # Sunday 1 Nov, the change
    monday = cal.state(utc(2026, 11, 2, 12, 30), None)                         # Mon 07:30 EST
    assert monday["blackout"] is False and monday["minutes_to_next"] == 55.0
    assert cal.state(utc(2026, 11, 2, 13, 30), None)["blackout"] is True       # Mon 08:30 EST


def test_fixed_windows_follow_the_settings_and_the_time_zone():
    cal = EventCalendar(ecfg(fixed_windows_et=[["09:00", "09:30"]]), tz="UTC")
    st = cal.state(utc(2026, 1, 13, 9, 15), None)
    assert st["blackout"] and st["next_ts"] == utc(2026, 1, 13, 9)
    assert st["next_title"] == "US data window 09:00-09:30 UTC time (no calendar)"
    assert cal.state(utc(2026, 1, 13, 13, 30), None)["blackout"] is False


def test_settings_refuse_an_empty_fixed_window_list():
    # the fixed windows are the fail-closed fallback when no calendar loads (spec 6.5): no switching them off
    with pytest.raises(ValueError, match="fixed_windows_et must be a non-empty list"):
        ecfg(fixed_windows_et=[])


def test_a_section_built_without_settings_and_no_fixed_windows_means_no_fallback_blackout():
    # the calendar's own path for an empty list: settings refuse one, a hand-built section can still hold it
    assert EventCalendar({**ECFG, "fixed_windows_et": []}).state(CPI_JAN, None) == nothing("fixed_windows")


def test_a_fixed_window_may_end_at_midnight():
    cal = EventCalendar(ecfg(fixed_windows_et=[["23:00", "24:00"]]))
    assert cal.state(et(2026, 1, 13, 23, 30), None)["blackout"] is True
    assert cal.state(et(2026, 1, 14), None)["blackout"] is True              # Tuesday's window ends here
    late = cal.state(et(2026, 1, 14) + 1, None)
    assert late["blackout"] is False and late["next_ts"] == et(2026, 1, 14, 23)


@pytest.mark.parametrize("window", [["25:00", "26:00"], ["08:60", "09:00"], ["-1:00", "09:00"], ["ab:cd", "09:00"],
                                    ["09:00", "08:30"], ["09:00", "09:00"], ["24:00", "24:00"]])
def test_impossible_fixed_windows_are_refused(window):
    # settings refuse these, and the calendar checks again for a section built without settings
    with pytest.raises(ValueError, match="fixed_windows_et"):
        ecfg(fixed_windows_et=[window])
    with pytest.raises(ValueError, match="fixed_windows_et has an impossible window"):
        EventCalendar({**ECFG, "fixed_windows_et": [window]})


def test_an_unknown_time_zone_is_refused():
    with pytest.raises(ValueError):
        EventCalendar(ECFG, tz="Mars/Olympus_Mons")


# --- real calendar versus fixed windows ---------------------------------------------------------

def test_only_a_real_calendar_may_move_positions():
    assert REAL_SOURCES == frozenset({"forexfactory", "file"})
    assert "fixed_windows" not in REAL_SOURCES and "none" not in REAL_SOURCES
    cal = EventCalendar(ECFG, static=STATIC_JAN)
    live = cal.state(CPI_JAN, [ev("CPI m/m", CPI_JAN)])
    file = cal.state(CPI_JAN, None)
    fixed = EventCalendar(ECFG).state(CPI_JAN, None)
    assert live["source"] in REAL_SOURCES and file["source"] in REAL_SOURCES
    assert fixed["source"] not in REAL_SOURCES and fixed["blackout"] is True

    def exit_view(st: dict) -> tuple:
        """How features.exit_inputs reads the state (spec 6.6): only a real calendar sets an event."""
        return (st["minutes_to_next"], st["kind"]) if st["source"] in REAL_SOURCES else (None, None)

    assert exit_view(live) == exit_view(file) == (0.0, "CPI")
    assert exit_view(fixed) == (None, None)
