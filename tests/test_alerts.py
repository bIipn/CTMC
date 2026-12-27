"""ctmc/alerts.py: instant Telegram alerts between the hourly desk reports (docs/PERPS_SPEC.md 6.19).

Why the module exists: FARTCOIN rose 10% in an hour and nothing popped up, because only buys were
announced. A watchlist coin that moves past its threshold must alert with no position and no buy.

DexScreener and Telegram answer through httpx.MockTransport, so nothing here touches the network. The one
retry_after wait goes through alerts._sleep, replaced by a recorder. Times are fixed epoch seconds. The bot
token, owner id and pair addresses are made up; the mints are the public ones listed in
tests/fixtures/public_addresses.txt. Nothing here writes a file.
"""
from __future__ import annotations

import ast
import copy
import inspect
import json
import logging
import os
import string
import subprocess
import sys
import types
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml

from ctmc import alerts
from ctmc.alerts import deliver_text, fetch_movers, mover_alerts, trade_alert
from ctmc.perps.config import PERPS_DEFAULTS, perps_config
from ctmc.perps.models import EXIT_REASONS, ClosedTrade, Position

ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
FARTCOIN = "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump"      # public token mints
WIN = "9QvRgJU4orfQacN2jWQ9jzU4nLHWuVqi8RT1udnepump"
WIF = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
WATCH = {"WIF": WIF, "FARTCOIN": FARTCOIN, "WIN": WIN}
DEX = "https://api.dexscreener.com/token-pairs/v1/solana/"   # + one mint
KEYS = {"symbol", "mint", "price", "h1", "h24", "liquidity_usd", "url"}
DATA_KEYS = KEYS - {"symbol", "mint"}
ACFG = copy.deepcopy(PERPS_DEFAULTS["alerts"])      # meme 10% in 1h or 30% in 24h, perps 3%, 2 h cooldown, 8 an hour
T0 = 1_797_595_200                                   # 2026-12-18 12:00:00 UTC
H = 3600
PT = ZoneInfo("America/Los_Angeles")
TOKEN = "123456789:" + "Tk" + "x" * 33               # a made-up bot token in Telegram's shape
SECRET = TOKEN.split(":")[1]
OWNER = "424242"                                     # a made-up owner id
ENV = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_OWNER_ID": OWNER, "TELEGRAM_CHAT_ID": OWNER}
B58 = "".join(c for c in string.digits + string.ascii_letters if c not in "0OIl")


def fake_mint(i: int) -> str:
    """A made-up mint in the base58 alphabet, built at run time so no address-shaped literal sits here."""
    return B58[i % 58] + B58[i // 58 % 58] + "z" * 42


def pair(mint: str, *, price="1.23", h1=10.4, h24=18.0, liq=900_000.0,
         url="https://dexscreener.com/solana/main_pool", chain="solana", name="FARTCOIN") -> dict:
    """A DexScreener pair in the recorded shape (prices as strings, changes in percent)."""
    return {"chainId": chain, "dexId": "raydium", "url": url, "pairAddress": "PAIR_MAIN",
            "baseToken": {"address": mint, "name": name, "symbol": name},
            "quoteToken": {"address": "QUOTE_MINT", "name": "Wrapped SOL", "symbol": "SOL"},
            "priceUsd": price, "priceChange": {"m5": 0.1, "h1": h1, "h6": 2.0, "h24": h24},
            "liquidity": {"usd": liq, "base": 1, "quote": 2}}


def raw(body, status: int = 200):
    """A responder that returns `body` as JSON text exactly (NaN and huge integers included)."""
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return lambda request: httpx.Response(status, content=content, headers={"content-type": "application/json"})


class Dex:
    """A DexScreener pairs endpoint: answers with the given pairs whose base token is the mint (or one of
    the comma-separated mints) in the path, or `respond`."""

    def __init__(self, pairs=(), *, respond=None) -> None:
        self.pairs = list(pairs)
        self.respond = respond
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.respond is not None:
            return self.respond(request)
        asked = request.url.path.rsplit("/", 1)[1].split(",")
        return httpx.Response(200, json=[p for p in self.pairs if p["baseToken"]["address"] in asked])

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    def asked(self) -> list[list[str]]:
        return [r.url.path.rsplit("/", 1)[1].split(",") for r in self.requests]


def by_symbol(rows: list[dict]) -> dict[str, dict]:
    return {r["symbol"]: r for r in rows}


def movers_for(pairs, watch=WATCH) -> dict[str, dict]:
    return by_symbol(fetch_movers(Dex(pairs).client(), watch))


def all_unknown(rows: list[dict]) -> bool:
    return all(r[k] is None for r in rows for k in DATA_KEYS)


def configured() -> dict:
    """The perps settings from this repository's config.yaml: the real watchlist and alert thresholds."""
    return perps_config(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")))


def mover(symbol: str = "FARTCOIN", h1=None, h24=None, price=1.23, **extra) -> dict:
    """A row as fetch_movers returns it."""
    return {"symbol": symbol, "mint": FARTCOIN, "price": price, "h1": h1, "h24": h24,
            "liquidity_usd": 1_000_000.0, "url": None, **extra}


def pt(*args, fold: int = 0) -> float:
    return datetime(*args, tzinfo=PT, fold=fold).timestamp()


def html_safe(text: str) -> bool:
    """No markup at all, and every & starts one of the entities Telegram HTML accepts."""
    if "<" in text or ">" in text:
        return False
    rest = text
    while "&" in rest:
        rest = rest[rest.index("&"):]
        if not rest.startswith(("&lt;", "&gt;", "&amp;", "&quot;", "&#x27;")):
            return False
        rest = rest[1:]
    return True


# ── fetch_movers ──────────────────────────────────────────────────────────────

def test_fetch_movers_keeps_the_most_liquid_pair_of_each_mint():
    pairs = [pair(FARTCOIN, price="1.10", h1=3.0, h24=5.0, liq=40_000.0, url="https://dexscreener.com/solana/thin_pool"),
             pair(FARTCOIN, price="1.23", h1=10.4, h24=18.0, liq=9_000_000.0,
                  url="https://dexscreener.com/solana/deep_pool"),
             pair(FARTCOIN, price="1.20", h1=9.0, h24=17.0, liq=2_000_000.0),
             pair(WIF, price="2.5", h1=-1.25, h24=4.0, liq=7_500_000.0, name="WIF"),
             # FARTCOIN as the quote side of another coin's pool, and a pool on another chain: neither counts
             {**pair("OTHER_BASE", price="99", liq=1e12), "quoteToken": {"address": FARTCOIN}},
             pair(FARTCOIN, price="50", liq=1e11, chain="ethereum")]
    dex = Dex(respond=raw(pairs))
    rows = fetch_movers(dex.client(), WATCH)
    assert [r["symbol"] for r in rows] == ["WIF", "FARTCOIN", "WIN"]           # one row per symbol, in order
    assert all(set(r) == KEYS for r in rows)
    got = by_symbol(rows)
    assert got["FARTCOIN"] == {"symbol": "FARTCOIN", "mint": FARTCOIN, "price": 1.23, "h1": 10.4, "h24": 18.0,
                               "liquidity_usd": 9_000_000.0, "url": "https://dexscreener.com/solana/deep_pool"}
    assert (got["WIF"]["price"], got["WIF"]["h1"], got["WIF"]["h24"]) == (2.5, -1.25, 4.0)   # percent, as given
    assert got["WIN"] == {"symbol": "WIN", "mint": WIN, "price": None, "h1": None, "h24": None,
                          "liquidity_usd": None, "url": None}                  # no pair: unknown, never 0
    assert [r.method for r in dex.requests] == ["GET"] * 3                   # one call per mint, in order
    assert [str(r.url) for r in dex.requests] == [DEX + WIF, DEX + FARTCOIN, DEX + WIN]


def test_fetch_movers_reads_the_recorded_dexscreener_shape():
    rows = json.loads((FIXTURES / "dexs_tokens_v1.3rows.json").read_text(encoding="utf-8"))
    watch = {r["baseToken"]["symbol"]: r["baseToken"]["address"] for r in rows}
    got = movers_for(rows, watch)
    assert set(got) == set(watch)
    for r in rows:
        m = got[r["baseToken"]["symbol"]]
        assert m["mint"] == r["baseToken"]["address"] and m["price"] == float(r["priceUsd"])
        assert (m["h1"], m["h24"]) == (r["priceChange"]["h1"], r["priceChange"]["h24"])
        assert m["liquidity_usd"] == r["liquidity"]["usd"] and m["url"] == r["url"]


def test_fetch_movers_one_get_per_mint_at_most_30_a_round():
    mints = [fake_mint(i) for i in range(32)]
    watch = {f"C{i}": m for i, m in enumerate(mints)}
    watch["DUP"] = mints[0]                       # a mint listed twice is asked once and reported under both names
    dex = Dex([pair(mints[0], liq=1.0), pair(mints[29], price="0.5", liq=2.0), pair(mints[31], liq=3.0)])
    rows = fetch_movers(dex.client(), watch)
    assert dex.asked() == [[m] for m in mints[:30]]                           # each once, in watchlist order
    assert all(r.url.scheme == "https" and r.url.host == "api.dexscreener.com" for r in dex.requests)
    got = by_symbol(rows)
    assert len(rows) == 33 and got["C0"]["price"] == got["DUP"]["price"] == 1.23 and got["C29"]["price"] == 0.5
    assert got["C1"]["price"] is None and got["C31"]["price"] is None        # past the 30 asked: unknown
    empty = Dex()
    assert fetch_movers(empty.client(), {}) == [] and fetch_movers(empty.client(), None) == []
    assert not empty.requests


@pytest.mark.parametrize("respond, calls", [
    (lambda r: httpx.Response(500, text="oops"), 3),                          # this call's own error: the others go on
    (lambda r: httpx.Response(404, text="not found"), 3),
    (lambda r: httpx.Response(429, headers={"retry-after": "5"}), 1),         # true of every call: the round ends
    (lambda r: httpx.Response(403, text="request blocked by cloudfront"), 1),
    (lambda r: httpx.Response(451, text="unavailable here"), 1),
    (lambda r: httpx.Response(302, headers={"location": "https://example.invalid/elsewhere"}), 1),
], ids=["500", "404", "429", "403", "451", "redirect"])
def test_fetch_movers_failed_call_yields_none_never_zero(respond, calls):
    dex = Dex(respond=respond)
    rows = fetch_movers(dex.client(), WATCH)
    assert [r["symbol"] for r in rows] == list(WATCH) and [r["mint"] for r in rows] == list(WATCH.values())
    assert all_unknown(rows)
    assert len(dex.requests) == calls                                         # never retried, redirect not followed


@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"),
                                 httpx.RemoteProtocolError("garbled")], ids=lambda e: type(e).__name__)
def test_fetch_movers_network_error_yields_none(exc):
    def respond(request):
        raise exc
    dex = Dex(respond=respond)
    rows = fetch_movers(dex.client(), WATCH)
    assert len(rows) == 3 and all_unknown(rows)
    assert len(dex.requests) == 1                                             # no connection: the round ends


def test_fetch_movers_one_failed_mint_leaves_the_others():
    mints = [fake_mint(i) for i in range(4)]
    watch = {f"C{i}": m for i, m in enumerate(mints)}

    def respond(request):
        mint = request.url.path.rsplit("/", 1)[1]
        if mint == mints[0]:
            return httpx.Response(503)
        if mint == mints[1]:
            return httpx.Response(200, content=b"<html>oops</html>")
        return httpx.Response(200, json=[pair(mint, price="0.25")])
    got = by_symbol(fetch_movers(Dex(respond=respond).client(), watch))
    assert got["C0"]["price"] is None and got["C1"]["h1"] is None
    assert got["C2"]["price"] == got["C3"]["price"] == 0.25


@pytest.mark.parametrize("body", [
    b"not json", b"", b"{", b"[1, 2", b'"a string"', b"42", b"null", b"{}", b'{"pairs": "nope"}',
    b"[" * 50_000 + b"]" * 50_000,                  # nested too deep to decode
    b"[" + b"9" * 5000 + b"]",                      # an integer too long for Python to read
    b"\xff\xfe\x00garbage",
], ids=["text", "empty", "open-brace", "cut", "string", "number", "null", "object", "pairs-text",
        "deep", "long-int", "bytes"])
def test_fetch_movers_malformed_json_yields_none(body):
    rows = fetch_movers(Dex(respond=raw(body)).client(), WATCH)
    assert [r["symbol"] for r in rows] == list(WATCH) and all_unknown(rows)


def test_fetch_movers_accepts_the_older_pairs_wrapper_and_skips_junk_rows():
    body = {"schemaVersion": "1.0.0", "pairs": [None, 7, "x", [], {"baseToken": "FARTCOIN"}, {"baseToken": {}},
                                                 pair(FARTCOIN)]}
    got = by_symbol(fetch_movers(Dex(respond=raw(body)).client(), WATCH))
    assert got["FARTCOIN"]["price"] == 1.23 and got["WIF"]["price"] is None


@pytest.mark.parametrize("change, blank", [
    ({"priceUsd": "1,23"}, "price"),
    ({"priceUsd": "0"}, "price"),
    ({"priceUsd": -1.5}, "price"),
    ({"priceUsd": True}, "price"),
    ({"priceUsd": 10 ** 400}, "price"),             # valid JSON, too big for a float
    ({"priceUsd": "Infinity"}, "price"),
    ({"priceUsd": float("nan")}, "price"),
    ({"priceUsd": None}, "price"),
    ({"priceChange": {"h1": float("nan"), "h24": 18.0}}, "h1"),
    ({"priceChange": {"h1": "ten", "h24": 18.0}}, "h1"),
    ({"priceChange": {"h1": 10.4}}, "h24"),
    ({"priceChange": {"h1": 10.4, "h24": 10 ** 400}}, "h24"),
    ({"priceChange": {"h1": 10.4, "h24": -150}}, "h24"),              # below -100% is impossible
    ({"priceChange": {"h1": 1e300, "h24": 18.0}}, "h1"),
    ({"priceChange": "up a lot"}, "h1"),
    ({"liquidity": {"usd": "deep"}}, "liquidity_usd"),
    ({"liquidity": [1, 2]}, "liquidity_usd"),
    ({"liquidity": {"usd": -5}}, "liquidity_usd"),
    ({"url": "https://evil.example/solana/x"}, "url"),
    ({"url": "javascript:alert(1)"}, "url"),
    ({"url": "http://dexscreener.com/solana/x"}, "url"),
    ({"url": 'https://dexscreener.com/solana/x"><b>'}, "url"),
    ({"url": "https://dexscreener.com/solana/" + "a" * 500}, "url"),
    ({"url": 12}, "url"),
])
def test_fetch_movers_malformed_values_are_none(change, blank):
    bad = {**pair(FARTCOIN), **change}
    row = by_symbol(fetch_movers(Dex(respond=raw([bad])).client(), WATCH))["FARTCOIN"]
    assert row[blank] is None
    good = {"price": 1.23, "h1": 10.4, "h24": 18.0, "liquidity_usd": 900_000.0,
            "url": "https://dexscreener.com/solana/main_pool"}
    assert {k: v for k, v in row.items() if k in good and row[k] is not None} == \
        {k: v for k, v in good.items() if row[k] is not None}                # every other field is intact


def test_fetch_movers_duplicate_pairs():
    main = pair(FARTCOIN, liq=5_000_000.0)
    richer_twin = {**copy.deepcopy(main), "priceUsd": "1.30", "liquidity": {"usd": 6_000_000.0}}
    tie = {**pair(FARTCOIN, price="1.25", liq=5_000_000.0), "url": "https://dexscreener.com/solana/tie_pool"}
    assert movers_for([main, copy.deepcopy(main)])["FARTCOIN"]["price"] == 1.23
    assert movers_for([main, richer_twin, copy.deepcopy(main)])["FARTCOIN"]["price"] == 1.30
    assert movers_for([main, tie])["FARTCOIN"]["price"] == 1.23                # a tie keeps the first
    assert movers_for([tie, main])["FARTCOIN"]["price"] == 1.25
    # equal liquidity: a pool with a usable price wins the tie; unknown liquidity ranks below any known
    no_price = {**pair(FARTCOIN, liq=5_000_000.0), "priceUsd": "n/a"}
    unknown_liq = {**pair(FARTCOIN, price="1.11"), "liquidity": {}}
    assert movers_for([no_price, main])["FARTCOIN"]["price"] == 1.23
    assert movers_for([unknown_liq, main])["FARTCOIN"]["price"] == 1.23
    only = movers_for([unknown_liq])["FARTCOIN"]
    assert only["price"] == 1.11 and only["liquidity_usd"] is None            # still the coin's price
    huge_liq = {**pair(FARTCOIN, price="7.0"), "liquidity": {"usd": 10 ** 400}}
    assert movers_for([huge_liq, main])["FARTCOIN"]["price"] == 1.23


def test_fetch_movers_the_deepest_pool_decides_even_when_its_price_is_broken():
    """Spec 6.19 keeps the pair with the highest liquidity.usd. A broken price on the deepest pool makes the price
    unknown; it never hands the row to a thin pool, whose 1h move could fake an alert (unknown never helps)."""
    deep = {**pair(FARTCOIN, h1=1.5, h24=3.0, liq=8_000_000.0), "priceUsd": "n/a"}
    thin = pair(FARTCOIN, price="1.90", h1=48.0, h24=60.0, liq=3_000.0, url="https://dexscreener.com/solana/thin_pool")
    for order in ([deep, thin], [thin, deep]):
        row = movers_for(order)["FARTCOIN"]
        assert (row["price"], row["h1"], row["h24"], row["liquidity_usd"]) == (None, 1.5, 3.0, 8_000_000.0)
        assert row["url"] == "https://dexscreener.com/solana/main_pool"
        assert mover_alerts([row], {}, {}, T0, ACFG)[0] == []                 # the thin pool's +48% never alerts


def test_fetch_movers_skips_odd_watchlist_entries():
    watch = {"FARTCOIN": FARTCOIN, "SLASH": "abc/def?x", "SHORT": "abc", "SPACED": " " + WIN + " ", "": WIF,
             7: WIF, "NUM": 7, "NONE": None}
    dex = Dex([pair(FARTCOIN), pair(WIN, price="0.0123")])
    got = by_symbol(fetch_movers(dex.client(), watch))
    assert dex.asked() == [[FARTCOIN], [WIN]]                                 # only real mints reach the URL
    assert set(got) == {"FARTCOIN", "SLASH", "SHORT", "SPACED"}               # rows need text symbols and mints
    assert got["SLASH"]["price"] is None and got["SHORT"]["price"] is None
    assert got["SPACED"]["mint"] == WIN and got["SPACED"]["price"] == 0.0123
    for watch in ("FARTCOIN", ["FARTCOIN"], 7):
        assert fetch_movers(Dex().client(), watch) == []
    # a row keeps the watchlist's own name (so callers can match it), minus control characters
    long_name = "LONGNAME" * 5
    rows = fetch_movers(Dex([pair(WIN)]).client(), {long_name: WIN, "CTRL\x00\nX": WIN})
    assert [r["symbol"] for r in rows] == [long_name, "CTRL X"]
    texts, _ = mover_alerts(rows[:1], {}, {}, T0, ACFG)
    assert len(texts) == 1 and len(texts[0].split()[1]) <= 24                # shortened only in the message


def test_fetch_movers_refuses_an_oversized_answer():
    huge = [pair(FARTCOIN)] + [{"pad": "x" * 1000}] * 10_000              # about 10 MB
    rows = fetch_movers(Dex(respond=raw(huge)).client(), WATCH)
    assert all_unknown(rows)


# ── mover_alerts ──────────────────────────────────────────────────────────────

def test_fartcoin_up_10pct_alerts_with_no_position_and_no_buy():
    pcfg = configured()
    watch = pcfg["report"]["meme_watchlist"]
    assert watch["FARTCOIN"] == FARTCOIN and pcfg["alerts"]["meme_h1_pct"] == 10
    dex = Dex([pair(FARTCOIN, price="1.23", h1=10.4, h24=18.0),
               pair(WIF, price="2.50", h1=0.4, h24=1.0, name="WIF"),
               pair(WIN, price="0.0123", h1=-0.5, h24=2.0, name="WIN")])
    movers = fetch_movers(dex.client(), watch)
    # nothing bought, nothing held: no position anywhere and no held flag on any row
    texts, state = mover_alerts(movers, {}, {}, T0, pcfg["alerts"])
    assert texts == ["🚀 FARTCOIN +10.4% in 1h · $1.23 · 24h +18.0% · not held"]
    assert json.loads(json.dumps(state, allow_nan=False)) == state and "FARTCOIN:up" in json.dumps(state)


def test_win_on_the_watchlist_alerts_on_its_24h_move():
    pcfg = configured()
    assert pcfg["report"]["meme_watchlist"]["WIN"] == WIN
    dex = Dex([pair(WIN, price="0.01234", h1=2.0, h24=35.0, name="WIN")])
    movers = fetch_movers(dex.client(), pcfg["report"]["meme_watchlist"])
    assert WIN in sum(dex.asked(), [])
    texts, _ = mover_alerts(movers, {}, {}, T0, pcfg["alerts"])
    assert texts == ["🚀 WIN +35.0% in 24h · $0.01234 · 1h +2.0% · not held"]


def test_down_moves_and_held_positions_read_clearly():
    texts, _ = mover_alerts([mover(h1=-12.5, h24=-20.0, price=0.98)], {}, {}, T0, ACFG)
    assert texts == ["🔻 FARTCOIN -12.5% in 1h · $0.98 · 24h -20.0% · not held"]
    texts, _ = mover_alerts([mover(h1=11.0, h24=4.0, held=True)], {}, {}, T0, ACFG)
    assert texts == ["🚀 FARTCOIN +11.0% in 1h · $1.23 · 24h +4.0% · held"]
    perps = {"SOL": {"price": 187.42, "chg_1h": -0.034, "chg_24h": -0.051, "held": True}}
    assert mover_alerts([], perps, {}, T0, ACFG)[0] == ["🔻 SOL -3.4% in 1h · $187.42 · 24h -5.1% · held"]
    # only an explicit True, or a positive count of open positions, says held
    for flag in (False, None, 0, "yes", float("nan"), -1, [], {}):
        texts, _ = mover_alerts([mover(h1=11.0, h24=4.0, held=flag)], {}, {}, T0, ACFG)
        assert texts[0].endswith("· not held"), flag
    texts, _ = mover_alerts([mover(h1=11.0, h24=4.0, held=2)], {}, {}, T0, ACFG)
    assert texts[0].endswith("· held")


def test_thresholds_are_inclusive_at_the_exact_boundary():
    def fired(movers=(), perps=None, acfg=ACFG) -> list[str]:
        return mover_alerts(list(movers), perps or {}, {}, T0, acfg)[0]
    assert fired([mover(h1=10.0, h24=0.0)]) and fired([mover(h1=-10.0, h24=0.0)])
    assert not fired([mover(h1=9.99, h24=29.99)]) and not fired([mover(h1=-9.99, h24=-29.99)])
    assert fired([mover(h1=0.0, h24=30.0)]) and fired([mover(h1=0.0, h24=-30.0)])
    assert fired(perps={"BTC": {"price": 97_250.0, "chg_1h": 0.03, "chg_24h": 0.01}})
    assert not fired(perps={"BTC": {"price": 97_250.0, "chg_1h": 0.0299, "chg_24h": 0.01}})
    assert fired(perps={"ETH": {"price": 3456.78, "chg_1h": -0.03, "chg_24h": None}})
    # 0.57 * 100 is 56.99999999999999 in floating point: the boundary still counts as reached
    assert fired(perps={"SOL": {"price": 187.42, "chg_1h": 0.57, "chg_24h": 0.6}}, acfg={**ACFG, "perps_h1_pct": 57})
    assert fired([mover(h1=0.29 * 100, h24=0.0)], acfg={**ACFG, "meme_h1_pct": 29})


def test_perps_moves_use_fractions_and_desk_prices():
    perps = {"BTC": {"price": 97_250.4, "chg_1h": 0.034, "chg_24h": 0.051},
             "ETH": {"price": 3456.784, "chg_1h": -0.031, "chg_24h": -0.042},
             "SOL": {"price": 187.42, "chg_1h": 0.0301, "chg_24h": None}}
    texts, _ = mover_alerts([], perps, {}, T0, ACFG)
    assert texts == ["🚀 BTC +3.4% in 1h · $97,250 · 24h +5.1% · not held",
                     "🔻 ETH -3.1% in 1h · $3,456.78 · 24h -4.2% · not held",
                     "🚀 SOL +3.0% in 1h · $187.42 · 24h n/a · not held"]
    texts, _ = mover_alerts([], {"BTC": {"price": None, "chg_1h": 0.04, "chg_24h": 0.05}}, {}, T0, ACFG)
    assert texts == ["🚀 BTC +4.0% in 1h · price n/a · 24h +5.0% · not held"]   # price unknown: still alerts


def test_perps_unknown_or_implausible_moves_never_alert():
    for row in ({"price": 97_250.0, "chg_1h": None}, {"price": 97_250.0}, {"price": 97_250.0, "chg_1h": "fast"},
                {"price": 97_250.0, "chg_1h": float("nan")}, {"price": 97_250.0, "chg_1h": float("inf")},
                {"price": 97_250.0, "chg_1h": 3.1},           # a percent where a fraction belongs (+310% in 1h)
                {"price": 97_250.0, "chg_1h": -1.5}, {"price": 97_250.0, "chg_1h": True},
                {"price": 97_250.0, "chg_1h": 10 ** 400}, None, "BTC", 5, []):
        assert mover_alerts([], {"BTC": row}, {}, T0, ACFG)[0] == [], row
    assert mover_alerts([], {"XYZ": {"price": 1.0, "chg_1h": 0.5}}, {}, T0, ACFG)[0] == []   # not a desk symbol
    for market in (None, [], "x", 7):
        assert mover_alerts([], market, {}, T0, ACFG)[0] == []


def test_cooldown_per_symbol_and_direction():
    up = [mover(h1=12.0, h24=0.0)]
    texts, state = mover_alerts(up, {}, {}, T0, ACFG)
    assert len(texts) == 1
    assert mover_alerts(up, {}, state, T0 + 2 * H - 1, ACFG)[0] == []          # inside cooldown_h (2 h)
    assert len(mover_alerts(up, {}, state, T0 + 2 * H, ACFG)[0]) == 1          # exactly 2 h later: outside
    down = [mover(h1=-12.0, h24=0.0)]
    assert len(mover_alerts(down, {}, state, T0 + 60, ACFG)[0]) == 1           # the other direction is its own key
    # a 24h move the same way shares the coin's key, so it stays quiet during the up cooldown
    assert mover_alerts([mover(h1=1.0, h24=35.0)], {}, state, T0 + H, ACFG)[0] == []
    assert len(mover_alerts(up, {}, state, T0 + H, {**ACFG, "cooldown_h": 0.5})[0]) == 1   # setting honoured
    # BTC perps and a meme listed as BTC are one coin: one key per direction
    texts, _ = mover_alerts([mover(symbol="BTC", h1=12.0, h24=0.0)],
                            {"BTC": {"price": 97_250.0, "chg_1h": 0.05, "chg_24h": 0.06}}, {}, T0, ACFG)
    assert texts == ["🚀 BTC +5.0% in 1h · $97,250 · 24h +6.0% · not held"]


def test_max_per_hour_is_a_rolling_hour_and_the_strongest_moves_go_first():
    acfg = {**ACFG, "max_per_hour": 3}
    many = [mover(symbol=f"C{i}", h1=10.0 + i, h24=0.0) for i in range(5)]     # C4 moved most
    texts, state = mover_alerts(many, {}, {}, T0, acfg)
    assert [t.split()[1] for t in texts] == ["C4", "C3", "C2"]
    # the capped coins were not announced, so they are not cooling down: they go out once there is room
    texts2, _ = mover_alerts(many, {}, state, T0 + H, acfg)
    assert [t.split()[1] for t in texts2] == ["C1", "C0"]
    others = [mover(symbol=f"D{i}", h1=-15.0, h24=0.0) for i in range(3)]
    assert mover_alerts(others, {}, state, T0 + H - 1, acfg)[0] == []           # still 3 in the last hour
    assert len(mover_alerts(others, {}, state, T0 + H, acfg)[0]) == 3          # a rolling hour later: room again
    # strength is the move against its own threshold: BTC +4.5% (1.5x) beats a meme +12% in 1h (1.2x)
    texts, _ = mover_alerts([mover(h1=12.0, h24=0.0)], {"BTC": {"price": 1e5, "chg_1h": 0.045, "chg_24h": 0.05}},
                            {}, T0, {**ACFG, "max_per_hour": 1})
    assert texts == ["🚀 BTC +4.5% in 1h · $100,000 · 24h +5.0% · not held"]


def test_state_stays_small_json_and_drops_expired_keys():
    state: dict = {}
    for step in range(2000):                      # a week of 5-minute polls, a new coin moving every time
        now = T0 + step * 300
        coins = [mover(symbol=f"C{step}", h1=11.0, h24=0.0), mover(symbol=f"N{step}", h1=-11.0, h24=0.0)]
        btc = {"BTC": {"price": 1e5, "chg_1h": 0.05 if step % 2 else -0.05, "chg_24h": 0.0}}
        _, state = mover_alerts(coins, btc, state, now, ACFG)
        state = json.loads(json.dumps(state, allow_nan=False))      # exactly what the engine keeps in kv
    assert len(json.dumps(state)) < 4000
    assert all(now - ts < 2 * H for ts in state["last"].values())            # expired keys are gone
    assert len(state["sent"]) <= ACFG["max_per_hour"] and all(now - ts < H for ts in state["sent"])


@pytest.mark.parametrize("state", [
    None, [], "junk", 7, {"last": "x", "sent": "y"}, {"last": {"FARTCOIN:up": "nan"}},
    {"last": {"FARTCOIN:up": float("nan")}}, {"last": {"FARTCOIN:up": 10 ** 400}},
    {"last": {"FARTCOIN:up": T0 + 10 * H}},              # a time in the future is not a real record
    {"last": {7: T0, "x" * 500: T0}, "sent": [None, "x", float("inf"), T0 + 10 * H, [T0]]},
    {"v": 99, "last": [], "sent": {}},
], ids=repr)
def test_malformed_state_is_tolerated(state):
    texts, new = mover_alerts([mover(h1=12.0, h24=0.0)], {}, state, T0, ACFG)
    assert texts == ["🚀 FARTCOIN +12.0% in 1h · $1.23 · 24h 0.0% · not held"]
    assert json.loads(json.dumps(new, allow_nan=False)) == new


def test_pure_inputs_are_not_changed_and_outputs_repeat():
    movers = [mover(h1=12.0, h24=0.0)]
    perps = {"BTC": {"price": 97_250.0, "chg_1h": 0.05, "chg_24h": 0.06}}
    state = {"v": 1, "last": {"ETH:up": T0 - 60}, "sent": [T0 - 60]}
    acfg = copy.deepcopy(ACFG)
    before = copy.deepcopy((movers, perps, state, acfg))
    first = mover_alerts(movers, perps, state, T0, acfg)
    assert (movers, perps, state, acfg) == before
    assert mover_alerts(movers, perps, state, T0, acfg) == first and first[1] is not state


def test_malformed_movers_never_alert_and_never_raise():
    junk = [None, 1, "FARTCOIN", [], {}, {"symbol": None, "h1": 50.0}, {"symbol": "", "h1": 50.0},
            {"symbol": "   ", "h1": 50.0}, {"symbol": 7, "h1": 50.0}, mover(h1="ten", h24=None),
            mover(h1=float("nan"), h24=float("inf")), mover(h1=10 ** 400, h24=-10 ** 400),
            mover(h1=True, h24=False), mover(h1=-150.0, h24=None), mover(h1=None, h24=None)]
    for m in junk:
        assert mover_alerts([m], {}, {}, T0, ACFG)[0] == [], m
    for movers in (None, "x", 7, {"symbol": "FARTCOIN", "h1": 50.0}):
        assert mover_alerts(movers, {}, {}, T0, ACFG)[0] == []


def test_unknown_parts_print_na_and_the_triggering_move_leads():
    texts, _ = mover_alerts([mover(symbol="WIN", h1=None, h24=35.0, price=None)], {}, {}, T0, ACFG)
    assert texts == ["🚀 WIN +35.0% in 24h · price n/a · 1h n/a · not held"]
    # both windows past their thresholds in opposite directions: one alert, led by the fresher 1h move
    texts, _ = mover_alerts([mover(h1=12.0, h24=-35.0)], {}, {}, T0, ACFG)
    assert texts == ["🚀 FARTCOIN +12.0% in 1h · $1.23 · 24h -35.0% · not held"]
    # the same coin listed twice: the first row counts, one alert
    texts, _ = mover_alerts([mover(h1=12.0, h24=0.0), mover(h1=-14.0, h24=0.0)], {}, {}, T0, ACFG)
    assert texts == ["🚀 FARTCOIN +12.0% in 1h · $1.23 · 24h 0.0% · not held"]


@pytest.mark.parametrize("price, shown", [
    (1.23, "$1.23"), (2.5, "$2.50"), (1234.5, "$1,234.50"), (0.5, "$0.50"), (0.0003989, "$0.0003989"),
    (0.01234, "$0.01234"), (0.00001234, "$0.00001234"), (0.1, "$0.10"), (3e-11, "$3.00e-11")])
def test_meme_prices_keep_four_significant_digits_below_a_dollar(price, shown):
    texts, _ = mover_alerts([mover(h1=12.0, h24=0.0, price=price)], {}, {}, T0, ACFG)
    assert f" · {shown} · " in texts[0]


def test_mover_text_is_escaped_cleaned_and_short():
    texts, _ = mover_alerts([mover(symbol="<b>F&amp;\x00\nX</b>", h1=12.0, h24=0.0)], {}, {}, T0, ACFG)
    assert texts == ["🚀 &lt;b&gt;F&amp;amp; X&lt;/b&gt; +12.0% in 1h · $1.23 · 24h 0.0% · not held"]
    assert html_safe(texts[0])
    texts, state = mover_alerts([mover(symbol="W" * 5000, h1=12.0, h24=0.0)], {}, {}, T0, ACFG)
    assert len(texts) == 1 and len(texts[0]) < 200 and len(json.dumps(state)) < 500


def test_disabled_alerts_odd_settings_and_odd_clocks():
    up = [mover(h1=12.0, h24=0.0)]
    assert mover_alerts(up, {}, {}, T0, {**ACFG, "enabled": False})[0] == []
    for acfg in (None, {}, "x", {"meme_h1_pct": None, "max_per_hour": "8", "cooldown_h": float("nan")},
                 {"meme_h1_pct": -5, "meme_h24_pct": 0, "max_per_hour": 0, "perps_h1_pct": True}):
        assert len(mover_alerts(up, {}, {}, T0, acfg)[0]) == 1, acfg       # unusable settings: the defaults
    assert mover_alerts(up, {}, {}, T0, {**ACFG, "meme_h1_pct": 15})[0] == []
    for now in (None, float("nan"), float("inf"), "now"):
        texts, new = mover_alerts(up, {}, {"last": {"WIF:up": T0}}, now, ACFG)
        assert texts == [] and json.loads(json.dumps(new, allow_nan=False)) == new


def test_cooldown_and_hourly_cap_count_real_seconds_across_dst():
    up = [mover(h1=12.0, h24=0.0)]
    # spring forward, 2026-03-08: from 01:30 PST to 03:30 PDT is two hours on the wall clock, one real hour
    start, wall_two_hours = pt(2026, 3, 8, 1, 30), pt(2026, 3, 8, 3, 30)
    assert wall_two_hours - start == H
    _, state = mover_alerts(up, {}, {}, start, ACFG)
    assert mover_alerts(up, {}, state, wall_two_hours, ACFG)[0] == []           # still inside the 2 h cooldown
    assert len(mover_alerts(up, {}, state, pt(2026, 3, 8, 4, 30), ACFG)[0]) == 1
    # fall back, 2026-11-01: 01:30 PDT and 01:30 PST are the same wall time, a real hour apart
    first, second = pt(2026, 11, 1, 1, 30, fold=0), pt(2026, 11, 1, 1, 30, fold=1)
    assert second - first == H
    acfg = {**ACFG, "max_per_hour": 1}
    _, state = mover_alerts([mover(symbol="A", h1=12.0, h24=0.0)], {}, {}, first, acfg)
    assert mover_alerts([mover(symbol="B", h1=12.0, h24=0.0)], {}, state, second - 1, acfg)[0] == []
    assert len(mover_alerts([mover(symbol="B", h1=12.0, h24=0.0)], {}, state, second, acfg)[0]) == 1


# ── trade_alert ───────────────────────────────────────────────────────────────

def position(**over) -> Position:
    row = dict(id="P1", variant="base", symbol="SOL", side="long", opened_at=T0, entry=187.42, qty=5.33,
               leverage=10, margin=100.0, stop=184.90, initial_stop=184.90, liq_price=170.10, r_usd=9.80, r_dist=2.52)
    row.update(over)
    return Position(**row)


def closed(**over) -> ClosedTrade:
    row = dict(id="P1", variant="base", symbol="SOL", side="long", opened_at=T0, closed_at=T0 + 2 * H + 10 * 60 + 59,
               entry=187.42, exit=191.0, qty=5.33, leverage=10, margin=100.0, gross=19.5, fees=1.1, funding=0.0,
               net=18.40, r_multiple=1.9, reason="stop_trail", piece=0)
    row.update(over)
    return ClosedTrade(**row)


def test_trade_alert_open_matches_the_spec_example():
    assert trade_alert("open", "base", position()) == \
        "🟢 LONG SOL 10x · base · entry 187.42 · stop 184.90 (-$9.80) · liq 170.10"


def test_trade_alert_close_matches_the_spec_example():
    assert trade_alert("close", "base", closed()) == \
        "✅ CLOSED SOL long +$18.40 (+1.9R) · trailing stop · held 2h10m"


@pytest.mark.parametrize("book, title", [("swing", "Long holds"), ("swing1h", "Long holds 1h")])
def test_a_ping_calls_the_long_hold_books_what_the_hourly_text_calls_them(book, title):
    assert trade_alert("open", book, position()) == \
        f"🟢 LONG SOL 10x · {title} · entry 187.42 · stop 184.90 (-$9.80) · liq 170.10"
    assert trade_alert("close", book, closed()) == \
        f"✅ CLOSED SOL long · {title} · +$18.40 (+1.9R) · trailing stop · held 2h10m"


def test_trade_alert_prices_follow_the_desk_rules():
    btc = position(symbol="BTC", side="short", entry=97_250.4, stop=97_775.0, liq_price=101_830.6, leverage=20,
                   r_usd=15.0)
    assert trade_alert("open", "score70", btc) == \
        "🔴 SHORT BTC 20x · score70 · entry 97,250 · stop 97,775 (-$15.00) · liq 101,831"
    eth = position(symbol="ETH", entry=3456.78, stop=3420.5, liq_price=3138.04, leverage=7.5, r_usd=1234.5)
    assert trade_alert("open", "base", eth) == \
        "🟢 LONG ETH 7.5x · base · entry 3,456.78 · stop 3,420.50 (-$1,234.50) · liq 3,138.04"


def test_trade_alert_close_variants():
    loss = closed(symbol="BTC", side="short", net=-15.2, r_multiple=-1.01, reason="stop_initial",
                  closed_at=T0 + 35 * 60)
    assert trade_alert("close", "base", loss) == "❌ CLOSED BTC short -$15.20 (-1.0R) · stop loss · held 35m"
    scratch = closed(net=0.3, r_multiple=0.03, reason="stop_breakeven", closed_at=T0 + 3 * H + 5 * 60)
    assert trade_alert("close", "base", scratch) == \
        "⚪ CLOSED SOL long +$0.30 (0.0R) · breakeven stop · held 3h05m"
    liq = closed(net=-100.0, r_multiple=-6.7, reason="liquidation", closed_at=T0 + 12 * 60)
    assert trade_alert("close", "base", liq) == "❌ CLOSED SOL long -$100.00 (-6.7R) · liquidated · held 12m"
    assert trade_alert("close", "ride", closed()) == \
        "✅ CLOSED SOL long · ride · +$18.40 (+1.9R) · trailing stop · held 2h10m"   # a book other than base is named
    part = closed(partial=True, piece=1, net=9.2, r_multiple=0.94, reason="partial", closed_at=T0 + 65 * 60)
    assert trade_alert("close", "base", part) == \
        "✂️ PARTIAL SOL long +$9.20 (+0.9R) · partial target · held 1h05m"         # never "CLOSED" while part stays open
    no_r = closed(net=-2.0, r_multiple=None)
    assert trade_alert("close", "base", no_r).startswith("❌ CLOSED SOL long -$2.00 (R n/a)")   # by net without R
    for code in EXIT_REASONS:                     # every exit reason reads as plain English
        reason = trade_alert("close", "base", closed(reason=code)).split(" · ")[1]
        assert reason and "_" not in reason and reason == reason.strip(), code
    odd = trade_alert("close", "base", closed(reason="<i>new</i>_code"))
    assert "&lt;i&gt;new&lt;/i&gt;" in odd and html_safe(odd)


@pytest.mark.parametrize("seconds, shown", [
    (0, "0s"), (59, "59s"), (60, "1m"), (35 * 60 + 59, "35m"), (H, "1h00m"), (2 * H + 10 * 60 + 59, "2h10m"),
    (49 * H + 5 * 60, "49h05m"), (72 * H - 1, "71h59m"),
    # from three days on, a long hold reads in days and hours
    (72 * H, "3d 0h"), (8 * 24 * H, "8d 0h"), (45 * 24 * H + 7 * H + 59 * 60, "45d 7h"), (135 * 24 * H + 23 * H, "135d 23h")])
def test_trade_alert_held_time(seconds, shown):
    assert trade_alert("close", "base", closed(closed_at=T0 + seconds)).endswith(f"· held {shown}")


def test_trade_alert_held_time_across_the_fall_back_hour():
    opened, shut = pt(2026, 11, 1, 1, 30, fold=0), pt(2026, 11, 1, 1, 30, fold=1)   # 01:30 PDT, then 01:30 PST
    assert trade_alert("close", "base", closed(opened_at=opened, closed_at=shut)).endswith("· held 1h00m")
    opened, shut = pt(2026, 3, 8, 1, 30), pt(2026, 3, 8, 3, 40)                       # across the lost hour
    assert trade_alert("close", "base", closed(opened_at=opened, closed_at=shut)).endswith("· held 1h10m")


def test_trade_alert_unknown_values_print_na():
    p = position(leverage=float("nan"), liq_price=None, r_usd=float("inf"), stop=float("nan"))
    assert trade_alert("open", "base", p) == \
        "🟢 LONG SOL (leverage n/a) · base · entry 187.42 · stop n/a (risk n/a) · liq n/a"
    c = closed(net=float("nan"), r_multiple=None, closed_at=T0 - 5)
    assert trade_alert("close", "base", c) == "⚪ CLOSED SOL long n/a (R n/a) · trailing stop · held n/a"
    for lev in (0, -5, 0.04, 5000, True, "ten"):                    # never "0x" or an absurd leverage
        assert "(leverage n/a)" in trade_alert("open", "base", position(leverage=lev)), lev
    ns = types.SimpleNamespace(symbol="ETH", side="short")          # any object with fewer fields
    assert trade_alert("open", "base", ns) == \
        "🔴 SHORT ETH (leverage n/a) · base · entry n/a · stop n/a (risk n/a) · liq n/a"
    assert trade_alert("close", "base", ns) == "⚪ CLOSED ETH short n/a (R n/a) · n/a · held n/a"


def test_trade_alert_escapes_every_dynamic_part():
    text = trade_alert("open", "<b>base</b>&\n", position(symbol="<SOL>"))
    assert text == ("🟢 LONG &lt;SOL&gt; 10x · &lt;b&gt;base&lt;/b&gt;&amp; · entry 187.42 · stop 184.90 (-$9.80) · "
                    "liq 170.10")
    odd_side = trade_alert("open", "base", position(side="<sideways>"))
    assert odd_side.startswith("⚪ &lt;SIDEWAYS&gt; SOL 10x") and html_safe(odd_side)
    long_book = trade_alert("close", "b" * 5000, closed(symbol="S" * 5000))
    assert len(long_book) < 300 and html_safe(long_book)


def test_trade_alert_kind_must_be_open_or_close():
    for kind in ("OPEN", "partial", "", None):
        with pytest.raises(ValueError):
            trade_alert(kind, "base", position())


# ── deliver_text ──────────────────────────────────────────────────────────────

def ok_chat(chat_id=int(OWNER), kind="private") -> dict:
    return {"ok": True, "result": {"id": chat_id, "type": kind, "first_name": "Owner"}}


def ok_send(chat_id=int(OWNER)) -> dict:
    return {"ok": True, "result": {"message_id": 7, "chat": {"id": chat_id, "type": "private"}, "text": "x"}}


def too_many(retry_after) -> httpx.Response:
    return httpx.Response(429, content=json.dumps({
        "ok": False, "error_code": 429, "description": f"Too Many Requests: retry after {retry_after}",
        "parameters": {"retry_after": retry_after}}).encode())


class Telegram:
    """A Telegram Bot API that records every call and answers each method from its own script."""

    def __init__(self, *, chat=(), send=()) -> None:
        self.calls: list[tuple[str, dict, httpx.Request]] = []
        self.script = {"getChat": list(chat), "sendMessage": list(send)}
        self.default = {"getChat": ok_chat(), "sendMessage": ok_send()}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[1]
        self.calls.append((method, json.loads(request.content), request))
        script = self.script[method]
        answer = script.pop(0) if script else self.default[method]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))

    def methods(self) -> list[str]:
        return [m for m, _, _ in self.calls]


@pytest.fixture
def slept(monkeypatch) -> list[float]:
    waits: list[float] = []
    monkeypatch.setattr(alerts, "_sleep", waits.append)
    return waits


def test_deliver_text_sends_one_html_message_to_the_private_owner(slept):
    tg = Telegram()
    text = "🚀 FARTCOIN +10.4% in 1h · $1.23 · 24h +18.0% · not held"
    assert deliver_text(text, tg.client(), ENV) is True
    assert tg.methods() == ["getChat", "sendMessage"] and slept == []
    (_, chat, first), (_, sent, second) = tg.calls
    assert chat == {"chat_id": OWNER}
    assert sent == {"chat_id": OWNER, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    assert first.method == second.method == "POST"
    assert str(second.url) == f"https://api.telegram.org/bot{TOKEN}/sendMessage"


def test_deliver_text_tolerates_whitespace_from_env_files(slept):
    env = {"TELEGRAM_BOT_TOKEN": f" {TOKEN}\r", "TELEGRAM_OWNER_ID": f"{OWNER} ", "TELEGRAM_CHAT_ID": f"\t{OWNER}\r\n"}
    tg = Telegram()
    assert deliver_text("hi", tg.client(), env) is True
    assert tg.calls[1][1]["chat_id"] == OWNER


@pytest.mark.parametrize("env", [
    {},
    None,
    {**ENV, "TELEGRAM_BOT_TOKEN": ""},
    {**ENV, "TELEGRAM_BOT_TOKEN": "123:abc/../../evil"},            # never builds a strange URL
    {**ENV, "TELEGRAM_BOT_TOKEN": TOKEN + "?x=1"},
    {**ENV, "TELEGRAM_BOT_TOKEN": "no-colon-at-all"},
    {**ENV, "TELEGRAM_OWNER_ID": "", "TELEGRAM_CHAT_ID": ""},
    {**ENV, "TELEGRAM_OWNER_ID": "abc", "TELEGRAM_CHAT_ID": "abc"},
    {**ENV, "TELEGRAM_OWNER_ID": "-100424242", "TELEGRAM_CHAT_ID": "-100424242"},     # a group, not a person
    {**ENV, "TELEGRAM_OWNER_ID": "４２４２４２", "TELEGRAM_CHAT_ID": "４２４２４２"},     # full-width digits
    {**ENV, "TELEGRAM_CHAT_ID": "434343"},                          # the chat is someone else's
    {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_OWNER_ID": OWNER},      # no chat id at all
], ids=lambda env: "none" if env is None else ",".join(f"{k[9:]}={v!r:.12}" for k, v in env.items()) or "empty")
def test_deliver_text_refuses_without_owner_only_settings(env, slept):
    tg = Telegram()
    assert deliver_text("hello", tg.client(), env) is False
    assert tg.calls == [] and slept == []


@pytest.mark.parametrize("chat", [
    ok_chat(kind="group"), ok_chat(kind="supergroup"), ok_chat(kind="channel"), ok_chat(chat_id=434343),
    ok_chat(chat_id=OWNER + "0"), ok_chat(chat_id=True),
    {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"},
    {"ok": True, "result": None}, {"ok": True}, [],
    httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"}),
    httpx.Response(200, content=b"<html>not json</html>"),
    httpx.ConnectError("no route"),
], ids=repr)
def test_deliver_text_needs_get_chat_to_confirm_the_private_owner(chat, slept):
    tg = Telegram(chat=[chat])
    assert deliver_text("hello", tg.client(), ENV) is False
    assert tg.methods() == ["getChat"] and slept == []


@pytest.mark.parametrize("reply", [
    ok_send(chat_id=434343),
    {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"},
    {"ok": True, "result": {"message_id": 7}},
    {"ok": True, "result": "sent"},
    httpx.Response(403, json={"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}),
    httpx.Response(500, text="oops"),
    httpx.Response(200, content=b"not json"),
    httpx.Response(302, headers={"location": "https://example.invalid/"}),
    httpx.ReadTimeout("slow"),
], ids=repr)
def test_deliver_text_counts_only_a_confirmed_send(reply, slept):
    tg = Telegram(send=[reply])
    assert deliver_text("hello", tg.client(), ENV) is False
    assert tg.methods() == ["getChat", "sendMessage"] and slept == []         # none of these is retried


def test_deliver_text_honours_one_retry_after_up_to_30s(slept):
    tg = Telegram(send=[too_many(5), ok_send()])
    assert deliver_text("hello", tg.client(), ENV) is True
    assert slept == [5] and tg.methods() == ["getChat", "sendMessage", "sendMessage"]
    slept.clear()
    assert deliver_text("hello", Telegram(send=[too_many(30)]).client(), ENV) is True and slept == [30]
    slept.clear()
    header_only = httpx.Response(429, headers={"retry-after": "4"}, json={"ok": False, "error_code": 429})
    assert deliver_text("hello", Telegram(send=[header_only]).client(), ENV) is True and slept == [4]


@pytest.mark.parametrize("first", [
    too_many(31), too_many(3600), too_many("soon"), too_many(-1), too_many(float("nan")), too_many(10 ** 400),
    httpx.Response(429, json={"ok": False, "error_code": 429}), httpx.Response(429, content=b"{}"),
], ids=["31s", "1h", "text", "negative", "nan", "huge", "missing", "empty"])
def test_deliver_text_does_not_wait_without_a_usable_retry_after(first, slept):
    tg = Telegram(send=[first, ok_send()])
    assert deliver_text("hello", tg.client(), ENV) is False
    assert slept == [] and tg.methods() == ["getChat", "sendMessage"]


def test_deliver_text_waits_at_most_once_per_message(slept):
    tg = Telegram(send=[too_many(2), too_many(2), ok_send()])
    assert deliver_text("hello", tg.client(), ENV) is False
    assert slept == [2] and tg.methods() == ["getChat", "sendMessage", "sendMessage"]
    slept.clear()
    tg = Telegram(chat=[too_many(1)], send=[too_many(1), ok_send()])        # a slow getChat uses up the one wait
    assert deliver_text("hello", tg.client(), ENV) is False
    assert slept == [1] and tg.methods() == ["getChat", "getChat", "sendMessage"]


def test_deliver_text_never_leaks_the_token(caplog, slept):
    caplog.set_level(logging.DEBUG)                     # every logger, httpx's request lines included
    caplog.set_level(logging.DEBUG, logger="httpx")     # even if something quietened httpx elsewhere
    caplog.set_level(logging.DEBUG, logger="ctmc.alerts")
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    scenarios = [
        Telegram(),
        Telegram(send=[httpx.Response(401, json={"ok": False, "error_code": 401, "description": f"Unauthorized {TOKEN}"})]),
        Telegram(send=[httpx.ConnectError(f"cannot reach {url}")]),
        Telegram(chat=[httpx.ReadTimeout(f"timed out on {url}")]),
        Telegram(send=[too_many(31)]),
        Telegram(send=[httpx.Response(302, headers={"location": url})]),
    ]
    results = [deliver_text("hello", tg.client(), ENV) for tg in scenarios]
    assert results == [True, False, False, False, False, False]
    assert any(r.name == "httpx" for r in caplog.records)          # httpx did log its request lines ...
    assert any(r.name == "ctmc.alerts" and r.levelno >= logging.WARNING for r in caplog.records)   # failures logged
    assert SECRET not in caplog.text                                # ... and nothing shows the token
    assert all(SECRET not in r.getMessage() for r in caplog.records)
    assert all(not isinstance(r, str) for r in results)


@pytest.mark.parametrize("case", [
    "env", "text", "group-chat", "chat-401", "send-unconfirmed", "send-500", "send-network", "send-429-too-long",
    "send-429-twice", "odd-client"])
def test_deliver_text_logs_every_failure_without_the_token(case, caplog, slept):
    """Spec 6.19: a failure returns False and is logged, never raised; the log never shows the token."""
    caplog.set_level(logging.DEBUG)
    env, text, client = ENV, "hello", None
    if case == "env":
        env = {**ENV, "TELEGRAM_CHAT_ID": "434343"}
    elif case == "text":
        text = "x" * 4097
    elif case == "group-chat":
        client = Telegram(chat=[ok_chat(kind="group")]).client()
    elif case == "chat-401":
        client = Telegram(chat=[httpx.Response(401, json={"ok": False, "description": f"Unauthorized {TOKEN}"})]).client()
    elif case == "send-unconfirmed":
        client = Telegram(send=[{"ok": True, "result": {"message_id": 7}}]).client()
    elif case == "send-500":
        client = Telegram(send=[httpx.Response(500, text="oops")]).client()
    elif case == "send-network":
        client = Telegram(send=[httpx.ConnectError(f"cannot reach api.telegram.org/bot{TOKEN}/sendMessage")]).client()
    elif case == "send-429-too-long":
        client = Telegram(send=[too_many(3600)]).client()
    elif case == "send-429-twice":
        client = Telegram(send=[too_many(1), too_many(1)]).client()
    elif case == "odd-client":
        client = object()
    assert deliver_text(text, client or Telegram().client(), env) is False
    warnings = [r for r in caplog.records if r.name == "ctmc.alerts" and r.levelno >= logging.WARNING]
    assert warnings, case
    assert SECRET not in caplog.text and all(SECRET not in r.getMessage() for r in caplog.records)


def test_deliver_text_refuses_empty_or_overlong_text(slept):
    for text in ("", "   ", None, 7, "x" * 4097):
        tg = Telegram()
        assert deliver_text(text, tg.client(), ENV) is False and tg.calls == []
    assert deliver_text("x" * 4096, Telegram().client(), ENV) is True


def test_deliver_text_never_raises(slept):
    class Broken:
        def post(self, *args, **kwargs):
            raise RuntimeError(f"boom {TOKEN}")
    assert deliver_text("hello", Broken(), ENV) is False
    assert deliver_text("hello", None, ENV) is False
    assert deliver_text("hello", object(), ENV) is False


def test_deliver_text_sleeps_with_time_sleep_by_default():
    import time
    assert alerts._sleep is time.sleep


# ── module contract ───────────────────────────────────────────────────────────

def test_public_functions_have_the_spec_signatures():
    names = {"fetch_movers": ["client", "watchlist"], "mover_alerts": ["movers", "perps_market", "state", "now", "acfg"],
             "trade_alert": ["kind", "book", "item"], "deliver_text": ["text", "client", "env"]}
    for name, params in names.items():
        sig = inspect.signature(getattr(alerts, name))
        if name == "trade_alert":        # the journal's explanation is keyword-only (6.19, 6.22)
            assert sig.parameters["explain"].kind is inspect.Parameter.KEYWORD_ONLY
            assert sig.parameters["explain"].default is None
            sig = sig.replace(parameters=[p for n, p in sig.parameters.items() if n != "explain"])
        assert list(sig.parameters) == params, name
        assert all(p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD for p in sig.parameters.values()), name
        defaults = {n: p.default for n, p in sig.parameters.items() if p.default is not inspect.Parameter.empty}
        assert defaults == ({"env": os.environ} if name == "deliver_text" else {}), name
    assert inspect.signature(deliver_text).parameters["env"].default is os.environ


def test_no_matplotlib_and_no_meme_imports():
    tree = ast.parse((ROOT / "ctmc" / "alerts.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not [n for n in imported if n.split(".")[0] == "matplotlib"]
    assert {n for n in imported if n.split(".")[0] == "ctmc"} <= {
        "ctmc.perps.models", "ctmc.perps.config", "ctmc.perps.feeds.base"}
    code = ("import sys, ctmc.alerts; "
            "print(sorted(m for m in sys.modules if m.split('.')[0] in ('matplotlib', 'ctmc')))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True,
                         timeout=60).stdout
    assert set(ast.literal_eval(out.strip())) <= {"ctmc", "ctmc.alerts", "ctmc.perps", "ctmc.perps.models",
                                                  "ctmc.perps.config", "ctmc.perps.feeds", "ctmc.perps.feeds.base"}
