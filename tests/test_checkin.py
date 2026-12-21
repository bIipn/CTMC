"""ctmc/checkin.py: the hourly command around the desk report (docs/PERPS_SPEC.md 6.20).

The command reads ./data and ./config.yaml, so every test runs in its own folder under tmp_path. Telegram is
an httpx.MockTransport, the movers fetch is injected and the desk's sleep is a no-op: no network, no waiting.
The token and the chat id are placeholders; the mints are the public ones in
tests/fixtures/public_addresses.txt.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import types
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from ctmc import checkin, desk
from ctmc.perps.models import Bar
from ctmc.perps.store import PerpsStore

WIF = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
FARTCOIN = "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump"
WIN = "9QvRgJU4orfQacN2jWQ9jzU4nLHWuVqi8RT1udnepump"
TOKEN = "123456:PLACEHOLDER-bot-token"
OWNER = "424242"
VM = {"load": [0.21, 0.30, 0.25], "cpus": 2, "mem_total_mb": 987.0, "mem_used_mb": 612.0,
      "swap_total_mb": 0.0, "swap_used_mb": 0.0, "uptime_s": 3600.0,
      "disk_total_gb": 29.0, "disk_used_gb": 12.1, "disk_pct": 41.7}
REAL_MOVERS = checkin._movers
REAL_CLIENT = checkin._client


def config(chart: bool = False, watchlist: bool = True) -> str:
    lines = ["leaders:", f"  WIF: {WIF}", f"  FARTCOIN: {FARTCOIN}", "perps:", "  report:",
             f"    chart: {'true' if chart else 'false'}"]
    if watchlist:
        lines += ["    meme_watchlist:", f"      WIF: {WIF}", f"      FARTCOIN: {FARTCOIN}", f"      WIN: {WIN}"]
    return "\n".join(lines) + "\n"


class Telegram:
    """A fake Bot API that records every call; it never reaches the network."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, httpx.Request]] = []
        self.fail: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((method, request))
        if method in self.fail:
            return httpx.Response(500, json={"ok": False, "error_code": 500})
        if method == "getChat":
            return httpx.Response(200, json={"ok": True, "result": {"id": int(OWNER), "type": "private"}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1, "chat": {"id": int(OWNER)}}})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]

    def texts(self) -> list[str]:
        return [json.loads(r.content)["text"] for m, r in self.calls if m == "sendMessage"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A folder laid out like the deployed checkout: ./config.yaml and ./data."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "config.yaml").write_text(config(), encoding="utf-8")
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_OWNER_ID", "TELEGRAM_CHAT_ID", "CTMC_VERSION"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(desk, "_sleep", lambda seconds: None)
    monkeypatch.setattr(desk, "desk_chart", lambda *args, **kwargs: b"\x89PNG stub")
    monkeypatch.setattr(desk, "vm_stats", lambda root: dict(VM))
    monkeypatch.setattr(checkin, "_movers", lambda cfg, client: None)
    return tmp_path


@pytest.fixture
def tg(monkeypatch):
    fake = Telegram()
    monkeypatch.setattr(checkin, "_client", fake.client)
    return fake


@pytest.fixture
def owner(monkeypatch):
    for key, value in (("TELEGRAM_BOT_TOKEN", TOKEN), ("TELEGRAM_OWNER_ID", OWNER), ("TELEGRAM_CHAT_ID", OWNER)):
        monkeypatch.setenv(key, value)


def perps_db(home: Path, now: float, *, bars: bool = False) -> None:
    store = PerpsStore(home / "data" / "perps.sqlite")
    store.put("perps_health", {"ts": now - 3, "paper": True, "venue": "hyperliquid", "books": {},
                               "market": {"BTC": {"price": 94_210.4, "chg_1h": 0.004, "chg_24h": -0.012}}})
    if bars:
        store.save_bars("BTC", "15m", [Bar(t=int(now - k * 900), o=94_000.0, h=94_100.0, l=93_900.0, c=94_050.0,
                                           v=1.0, src="hyperliquid") for k in range(200, 0, -1)])
    store.close()


def sent_rows(home: Path) -> list[tuple]:
    with closing(sqlite3.connect(home / "data" / "checkins.sqlite")) as db:
        return db.execute("SELECT * FROM sent ORDER BY ts").fetchall()


def sent_columns(home: Path) -> list[str]:
    with closing(sqlite3.connect(home / "data" / "checkins.sqlite")) as db:
        return [row[1] for row in db.execute("PRAGMA table_info(sent)")]


# --- message() and deliver() keep their old shapes ----------------------------------------------

def test_message_returns_plain_text_and_the_two_old_flags(home):
    text, healthy, complete = checkin.message(home / "data", time.time(), "Hourly check")
    assert isinstance(text, str) and healthy is False and complete is False
    assert "CTMC Desk · Paper" in text and "No real orders" in text
    assert "<b>" not in text and "<pre>" not in text
    assert "Perps unavailable" in text


def test_message_reads_the_meme_runner_heartbeat(home):
    now = time.time()
    with closing(sqlite3.connect(home / "data" / "paper.sqlite")) as db:
        db.execute("CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO kv VALUES ('paper_health', ?)",
                   (json.dumps({"ts": now - 5, "paper": True, "x": False, "smart_wallets": False,
                                "leaders_age_s": {"WIF": 2}, "queue": 0, "guard": False, "open": 0,
                                "cash": 100.0, "halt": False}),))
        db.commit()
    text, healthy, complete = checkin.message(home / "data", now, "Hourly check")
    assert healthy is False and complete is False          # the spot runner no longer decides health
    assert "Cash $100.00" not in text


def test_deliver_refuses_before_using_the_client_when_the_owner_is_not_set(home, monkeypatch):
    with pytest.raises(ValueError, match="owner not configured"):
        checkin.deliver("hello", None)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_OWNER_ID", "22")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "21")
    with pytest.raises(ValueError, match="owner not configured"):
        checkin.deliver("hello", None)


def test_deliver_sends_a_desk_report_through_the_desk(home, tg, owner):
    report = checkin._report(home / "data", time.time(), "Hourly check", cfg={})
    with tg.client() as client:
        checkin.deliver(report, client)
    assert tg.methods()[0] == "getChat" and "sendMessage" in tg.methods()
    assert tg.texts() == report.parts


def test_deliver_escapes_plain_text(home, tg, owner):
    with tg.client() as client:
        checkin.deliver("Cash <b>up</b> & running", client)
    assert tg.texts() == ["Cash &lt;b&gt;up&lt;/b&gt; &amp; running"]
    body = json.loads(tg.calls[-1][1].content)
    assert body["parse_mode"] == "HTML" and body["disable_web_page_preview"] is True


def test_deliver_raises_when_telegram_does_not_confirm(home, tg, owner):
    tg.fail.add("sendMessage")
    with tg.client() as client, pytest.raises(ValueError) as caught:
        checkin.deliver("hello", client)
    assert TOKEN not in str(caught.value)


# --- the command --------------------------------------------------------------------------------

def test_a_plain_run_prints_the_report_and_never_calls_telegram(home, tg, capsys):
    checkin.main([])
    out = capsys.readouterr().out
    assert "CTMC Desk · Paper" in out and "No real orders" in out
    assert tg.calls == []
    assert not (home / "data" / "checkins.sqlite").exists()


def test_startup_marks_the_header(home, tg, capsys):
    checkin.main(["--startup"])
    assert "CTMC Desk · Paper · Startup" in capsys.readouterr().out


def test_preview_writes_the_chart_page_and_text(home, tg, capsys):
    (home / "config.yaml").write_text(config(chart=True), encoding="utf-8")
    perps_db(home, time.time(), bars=True)
    out = home / "preview"
    checkin.main(["--preview", str(out)])
    printed = capsys.readouterr().out
    assert (out / "desk.png").read_bytes() == b"\x89PNG stub"
    page = (out / "desk.html").read_text(encoding="utf-8")
    assert page.lower().startswith("<!doctype html>") and 'charset="utf-8"' in page
    assert "desk.png" in page and "CTMC Desk · Paper" in page and "Base" in page
    text = (out / "desk.txt").read_text(encoding="utf-8")
    assert "CTMC Desk · Paper" in text and "<b>" not in text and text.strip() in printed
    assert tg.calls == []


def test_the_preview_page_has_no_extra_blank_line_after_a_table_and_telegram_text_is_unchanged():
    """The page shows text with pre-wrap, so the line break Telegram swallows after </pre> would
    show there as an empty line. Only the page drops it: the parts Telegram gets stay as they are."""
    part = "<b>📈 Perps</b>\n<b>Books</b>\n<pre>Book   Pos\nbase     3</pre>\nToo early to tell.\n\n" \
           "<b>Exits</b>\n<pre>Exit  N</pre>\n\n<b>Filters</b>\n<pre>x</pre>"
    rep = desk.DeskReport([part], "<b>CTMC Desk · Paper</b>", b"\x89PNG stub", "plain", True, True, False)
    page = checkin._page(rep)
    assert "base     3</pre>Too early to tell." in page                 # the next line follows the table
    assert "<pre>Exit  N</pre>\n<b>Filters</b>" in page                # one blank line between blocks stays
    assert "</pre>\n\n" not in page and "<pre>x</pre></div>" in page
    assert rep.parts == [part]                                         # Telegram's text is untouched


def test_preview_without_a_chart_removes_an_old_picture(home, tg):
    out = home / "preview"
    out.mkdir()
    (out / "desk.png").write_bytes(b"old")
    checkin.main(["--preview", str(out)])
    assert not (out / "desk.png").exists()
    assert "desk.png" not in (out / "desk.html").read_text(encoding="utf-8")
    assert (out / "desk.txt").exists()


def test_send_migrates_the_old_table_and_suppresses_only_true_duplicates(home, tg, owner, capsys):
    with closing(sqlite3.connect(home / "data" / "checkins.sqlite")) as db:
        db.execute("CREATE TABLE sent(ts REAL, healthy INTEGER, complete INTEGER)")
        db.execute("INSERT INTO sent VALUES (?, 0, 0)", (time.time() - 600,))
        db.commit()
    checkin.main(["--send"])                                  # old row: perps_healthy unknown, never a duplicate
    assert "Telegram private delivery confirmed" in capsys.readouterr().out
    assert sent_columns(home) == ["ts", "healthy", "complete", "perps_healthy"]
    rows = sent_rows(home)
    assert len(rows) == 2 and rows[0][3] is None and rows[1][1:] == (0, 0, 0)
    sends = tg.methods().count("sendMessage")
    assert sends >= 1                                         # the short report is one text part, plus the chart

    checkin.main(["--send"])                                  # same flags within 45 minutes
    assert "Duplicate suppressed" in capsys.readouterr().out
    assert tg.methods().count("sendMessage") == sends and len(sent_rows(home)) == 2

    perps_db(home, time.time())                               # the perps engine is up now: a new state
    checkin.main(["--send"])
    assert "Telegram private delivery confirmed" in capsys.readouterr().out
    rows = sent_rows(home)
    assert len(rows) == 3 and rows[-1][1:] == (1, 0, 1)   # healthy now follows the perps heartbeat


def test_a_row_dated_in_the_future_never_silences_the_report(home, tg, owner, capsys):
    """After the clock is set back (a row written an hour or a day ahead), the report still goes out, and
    suppression then follows the row it just wrote."""
    now = time.time()
    rep = checkin._report(Path("data"), now, "Hourly check")                # this report's flags
    flags = (int(rep.healthy), int(rep.complete), int(rep.perps_healthy))
    with closing(sqlite3.connect(home / "data" / "checkins.sqlite")) as db:
        db.execute("CREATE TABLE sent(ts REAL, healthy INTEGER, complete INTEGER, perps_healthy INTEGER)")
        db.execute("INSERT INTO sent VALUES (?, ?, ?, ?)", (now + 86400, *flags))
        db.commit()
    capsys.readouterr()
    checkin.main(["--send"])
    assert "Telegram private delivery confirmed" in capsys.readouterr().out
    sends = tg.methods().count("sendMessage")
    checkin.main(["--send"])                                  # minutes later, same state: now a true duplicate
    assert "Duplicate suppressed" in capsys.readouterr().out
    assert tg.methods().count("sendMessage") == sends and len(sent_rows(home)) == 2


def test_send_failure_exits_and_records_nothing(home, tg, owner):
    tg.fail.add("sendMessage")
    with pytest.raises(SystemExit) as caught:
        checkin.main(["--send"])
    assert str(caught.value).startswith("Telegram delivery failed")
    assert TOKEN not in str(caught.value)
    assert sent_rows(home) == []


def test_send_without_owner_settings_exits_without_calling_telegram(home, tg):
    with pytest.raises(SystemExit) as caught:
        checkin.main(["--send"])
    assert "owner not configured" in str(caught.value)
    assert tg.calls == [] and sent_rows(home) == []


def test_a_second_sender_waits_then_exits_cleanly_while_the_first_holds_the_lock(home, tg, owner, monkeypatch):
    monkeypatch.setattr(checkin, "_LOCK_WAIT_S", 0.2)
    with closing(sqlite3.connect(home / "data" / "checkins.sqlite", isolation_level=None)) as other:
        other.execute("CREATE TABLE sent(ts REAL, healthy INTEGER, complete INTEGER, perps_healthy INTEGER)")
        other.execute("BEGIN IMMEDIATE")                      # another check-in is in the middle of sending
        with pytest.raises(SystemExit) as caught:
            checkin.main(["--send"])
        other.execute("ROLLBACK")
    assert "another check-in is still sending" in str(caught.value)
    assert tg.calls == [] and sent_rows(home) == []


def test_an_unreadable_state_file_exits_cleanly_without_sending(home, tg, owner):
    (home / "data" / "checkins.sqlite").write_bytes(b"this is not a database at all, just text" * 40)
    with pytest.raises(SystemExit) as caught:
        checkin.main(["--send"])
    assert str(caught.value) == "Check-in state unavailable: DatabaseError"
    assert tg.calls == []


# --- movers -------------------------------------------------------------------------------------

def test_movers_come_from_ctmc_alerts_with_the_watchlist_and_the_client(home, tg, monkeypatch, capsys):
    monkeypatch.setattr(checkin, "_movers", REAL_MOVERS)
    seen = []

    def fetch_movers(client, watchlist):
        seen.append((client, dict(watchlist)))
        return [{"symbol": "FARTCOIN", "mint": FARTCOIN, "price": 1.5, "h1": 12.0, "h24": 20.0,
                 "liquidity_usd": 1e6, "url": ""}]

    monkeypatch.setitem(sys.modules, "ctmc.alerts", types.SimpleNamespace(fetch_movers=fetch_movers))
    checkin.main([])
    out = capsys.readouterr().out
    assert "CTMC Desk · Paper" in out
    assert len(seen) == 1 and isinstance(seen[0][0], httpx.Client)
    assert seen[0][1] == {"WIF": WIF, "FARTCOIN": FARTCOIN, "WIN": WIN}
    assert tg.calls == []                                     # the fake fetch made no request


@pytest.mark.parametrize("module", ["missing", "raises", "odd"])
def test_movers_that_fail_still_leave_a_report(home, tg, monkeypatch, capsys, module):
    monkeypatch.setattr(checkin, "_movers", REAL_MOVERS)

    def broken(client, watchlist):
        raise RuntimeError("dexscreener down")

    fake = {"missing": None, "raises": types.SimpleNamespace(fetch_movers=broken),
            "odd": types.SimpleNamespace(fetch_movers=lambda client, watchlist: "not a list")}[module]
    monkeypatch.setitem(sys.modules, "ctmc.alerts", fake)
    checkin.main([])
    assert "CTMC Desk · Paper" in capsys.readouterr().out


def test_no_watchlist_means_no_movers_fetch(home, tg, monkeypatch, capsys):
    (home / "config.yaml").write_text(config(watchlist=False), encoding="utf-8")
    monkeypatch.setattr(checkin, "_movers", REAL_MOVERS)
    called = []
    monkeypatch.setitem(sys.modules, "ctmc.alerts",
                        types.SimpleNamespace(fetch_movers=lambda client, watchlist: called.append(1) or []))
    checkin.main([])
    assert called == [] and "No real orders" in capsys.readouterr().out


def test_the_real_client_has_a_timeout_and_no_redirects():
    with REAL_CLIENT() as client:
        assert isinstance(client, httpx.Client)
        assert client.follow_redirects is False and client.timeout.read is not None
