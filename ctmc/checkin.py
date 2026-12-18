"""Hourly desk report for the owner: python -m ctmc.checkin [--send] [--startup] [--preview DIR].

Without --send it only prints the report. --send delivers it to the owner's private Telegram chat (an
owner-only setup is required) unless the same state was already sent in the last 45 minutes. --preview DIR
writes desk.png, desk.html and desk.txt there, to look at the report before it goes out.
"""
from __future__ import annotations

import argparse
import dataclasses
import html
import importlib
import logging
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Mapping

import httpx

from ctmc import desk
from ctmc.config import load
from ctmc.perps.config import perps_config

log = logging.getLogger(__name__)

DATA = Path("data")
SUPPRESS_S = 2700                # the same state is not sent twice within 45 minutes
_LOCK_WAIT_S = 90.0              # a second run waits this long for one that is still sending
_HOURLY = {"hourly check", "hourly"}
_TEXT_LIMIT = 3900


def _settings() -> dict:
    """config.yaml, or no settings at all when it cannot be read: the report then says what is missing."""
    try:
        return load()
    except Exception as exc:
        log.warning("config.yaml could not be read (%s); the report uses the defaults", type(exc).__name__)
        return {}


def _titled(rep: desk.DeskReport, title: str) -> desk.DeskReport:
    """A startup (or other non-hourly) report says so in its header line."""
    label = desk._clean(title, 40)
    if not label or label.lower() in _HOURLY:
        return rep
    old, new = f"<b>{desk.TITLE}</b>", f"<b>{html.escape(f'{desk.TITLE} · {label}', quote=False)}</b>"
    parts = list(rep.parts)
    parts[0] = parts[0].replace(old, new, 1)
    return dataclasses.replace(rep, parts=parts, caption=rep.caption.replace(old, new, 1),
                               plain=rep.plain.replace(desk.TITLE, f"{desk.TITLE} · {label}", 1))


def _report(root: Path, now: float, title: str = "Hourly check", *, cfg: Mapping | None = None,
            movers: list[dict] | None = None, vm: dict | None = None) -> desk.DeskReport:
    rep = desk.build(Path(root), now, _settings() if cfg is None else cfg, movers=movers, vm=vm)
    return _titled(rep, title)


def message(root, now, title):
    """(plain text, healthy, complete): the report as older callers read it."""
    rep = _report(Path(root), now, title)
    return rep.plain, rep.healthy, rep.complete


def _text_report(text: str) -> desk.DeskReport:
    """Plain text as a desk report: escaped and split at line ends into Telegram-sized parts."""
    parts, cur = [], ""
    for line in html.escape(text, quote=False).split("\n"):
        for piece in desk._cut_line(line, _TEXT_LIMIT):
            joined = piece if not cur else cur + "\n" + piece
            if cur and len(joined) > _TEXT_LIMIT:
                parts.append(cur)
                cur = piece
            else:
                cur = joined
    if cur.strip():
        parts.append(cur)
    return desk.DeskReport(parts, "", None, text, False, False, False)


def deliver(text, client, env=os.environ) -> None:
    """Send a desk report (or plain text) to the owner's private chat. Raises ValueError before touching
    the client when Telegram is not set up for the owner only, and when any part is not confirmed."""
    if desk._owner(env) is None:
        raise ValueError("owner not configured")
    report = text if isinstance(text, desk.DeskReport) else _text_report(str(text))
    if not report.parts:
        raise ValueError("nothing to send")
    if not desk.deliver(report, client, env=env):
        raise ValueError("delivery unconfirmed")


def _client() -> httpx.Client:
    return httpx.Client(timeout=12, follow_redirects=False)


def _movers(cfg: Mapping, client: httpx.Client) -> list[dict] | None:
    """Watchlist prices from DexScreener through ctmc.alerts; None when there is no watchlist or no answer."""
    try:
        watch = perps_config(dict(cfg))["report"]["meme_watchlist"]
    except Exception:
        return None
    if not isinstance(watch, Mapping) or not watch:
        return None
    try:
        alerts = importlib.import_module("ctmc.alerts")
        movers = alerts.fetch_movers(client, dict(watch))
    except Exception as exc:
        log.warning("watchlist prices unavailable (%s)", type(exc).__name__)
        return None
    return movers if isinstance(movers, list) else None


def _dotenv() -> None:
    """The .env loader: ctmc.env once it exists, else the command line's own (a heavier import)."""
    try:
        from ctmc.env import _load_dotenv
    except ImportError:
        from ctmc.__main__ import _load_dotenv
    _load_dotenv()


def _print(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:               # a terminal without UTF-8 still gets the report
        encoding = sys.stdout.encoding or "ascii"
        print(text.encode(encoding, "replace").decode(encoding))


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CTMC Desk preview</title>
<style>
body {{ background: #0e1621; color: #e6edf3; margin: 0; padding: 16px;
       font: 15px/1.45 -apple-system, "Segoe UI", Roboto, sans-serif; }}
.msg {{ background: #182533; border-radius: 12px; padding: 10px 12px; margin: 0 auto 10px; max-width: 420px;
       white-space: pre-wrap; overflow-wrap: anywhere; }}
.msg img {{ display: block; width: 100%; border-radius: 8px; margin-bottom: 8px; }}
pre {{ font: 13px/1.35 ui-monospace, Menlo, Consolas, monospace; margin: 0; white-space: pre; overflow-x: auto; }}
</style></head>
<body>
{body}
</body></html>
"""


def _page(rep: desk.DeskReport) -> str:
    """A phone-width page that looks like the Telegram messages (the parts are our own escaped HTML).
    A browser already breaks the line after a <pre> block, so the newline that follows one in the text
    is dropped here (only here: Telegram needs it), or every table would gain a blank line."""
    blocks = []
    if rep.chart:
        blocks.append(f'<div class="msg"><img src="desk.png" alt="desk chart">{rep.caption}</div>')
    blocks += ['<div class="msg">' + part.replace("</pre>\n", "</pre>") + "</div>" for part in rep.parts]
    return _PAGE.format(body="\n".join(blocks))


def _preview(rep: desk.DeskReport, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    picture = out / "desk.png"
    if rep.chart:
        picture.write_bytes(rep.chart)
    elif picture.exists():                   # an old picture would show a chart this report does not have
        picture.unlink()
    (out / "desk.html").write_text(_page(rep), encoding="utf-8")
    (out / "desk.txt").write_text(rep.plain + "\n", encoding="utf-8")


def _migrate(db: sqlite3.Connection) -> None:
    """sent(ts, healthy, complete) gains perps_healthy; old rows keep NULL, so they never match a new state."""
    db.execute("CREATE TABLE IF NOT EXISTS sent(ts REAL, healthy INTEGER, complete INTEGER, perps_healthy INTEGER)")
    columns = {row[1] for row in db.execute("PRAGMA table_info(sent)")}
    if "perps_healthy" not in columns:
        try:
            db.execute("ALTER TABLE sent ADD COLUMN perps_healthy INTEGER")
        except sqlite3.OperationalError as exc:            # another run added it first
            if "duplicate column" not in str(exc).lower():
                raise


def _reason(exc: BaseException) -> str:
    """Our own refusals are plain words; anything else is named by its type (never its message)."""
    if isinstance(exc, ValueError) and str(exc) in ("owner not configured", "delivery unconfirmed",
                                                    "nothing to send"):
        return str(exc)
    return type(exc).__name__


def _state_trouble(exc: sqlite3.Error) -> str:
    if "locked" in str(exc).lower():
        return f"another check-in is still sending (no answer within {_LOCK_WAIT_S:g} s)"
    return type(exc).__name__


def _send(rep: desk.DeskReport, now: float, client: httpx.Client) -> None:
    """Deliver unless the same (healthy, perps_healthy, complete) went out in the last 45 minutes."""
    DATA.mkdir(parents=True, exist_ok=True)
    flags = (int(rep.healthy), int(rep.perps_healthy), int(rep.complete))
    try:
        db = sqlite3.connect(DATA / "checkins.sqlite", timeout=_LOCK_WAIT_S, isolation_level=None)
    except sqlite3.Error as exc:
        raise SystemExit("Check-in state unavailable: " + _state_trouble(exc)) from None
    with closing(db):
        try:
            _migrate(db)
            db.execute("BEGIN IMMEDIATE")       # one sender at a time: a second run waits, then sees this row
            # the row written last, not the latest time: after the clock is set back, a row dated ahead
            # must not stay "last" (and silence the report) until real time passes it
            last = db.execute("SELECT ts, healthy, perps_healthy, complete FROM sent ORDER BY rowid DESC LIMIT 1"
                              ).fetchone()
        except sqlite3.Error as exc:
            raise SystemExit("Check-in state unavailable: " + _state_trouble(exc)) from None
        try:
            if last and isinstance(last[0], (int, float)) and 0 <= now - last[0] < SUPPRESS_S \
                    and tuple(last[1:]) == flags:
                db.execute("ROLLBACK")
                _print("Duplicate suppressed")
                return
            try:
                deliver(rep, client)
            except Exception as exc:
                raise SystemExit("Telegram delivery failed: " + _reason(exc)) from None
            try:
                db.execute("INSERT INTO sent (ts, healthy, complete, perps_healthy) VALUES (?, ?, ?, ?)",
                           (now, flags[0], flags[2], flags[1]))
                db.execute("COMMIT")
            except sqlite3.Error as exc:
                raise SystemExit("Telegram private delivery confirmed, but the check-in state was not saved: "
                                 + _state_trouble(exc)) from None
        except BaseException:
            if db.in_transaction:
                try:
                    db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
    _print("Telegram private delivery confirmed")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--send", action="store_true", help="deliver to the owner's private Telegram chat")
    parser.add_argument("--startup", action="store_true", help="mark the report as the startup report")
    parser.add_argument("--preview", metavar="DIR", help="write desk.png, desk.html and desk.txt into DIR")
    args = parser.parse_args(argv)
    _dotenv()
    now = time.time()
    cfg = _settings()
    with _client() as client:
        movers = _movers(cfg, client)
        rep = _report(DATA, now, "Startup" if args.startup else "Hourly check", cfg=cfg, movers=movers)
        _print(rep.plain)
        if args.preview:
            _preview(rep, Path(args.preview))
        if args.send:
            _send(rep, now, client)


if __name__ == "__main__":
    main()
