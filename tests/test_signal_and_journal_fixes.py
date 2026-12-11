"""Hack admissions, retweets, post links, holder data, whale balances and the journal prune - no network.

Each test fails on the code before its fix and passes after it. Coins are the public sample
addresses of tests/fixtures/public_addresses.txt; accounts are the test accounts of
tests/test_engine_shadow.py.
"""
import asyncio
import sqlite3
import threading
import time
import types

import pytest
import test_candidates as C
import test_engine_shadow as S
import test_live_shapes as L

from ctmc import outcomes
from ctmc.candidates import CandidateJournal, prune_file
from ctmc.feeds.twitter import XFilteredStream, extract_coins, tweet_from_v2
from ctmc.safety.checker import SAFETY_CODES, people_holders
from ctmc.safety.rugwatch import RugWatch
from ctmc.signals.hackguard import ADMISSIONS, hack_report

MINT, MINT2, ELON = S.MINT, S.MINT2, S.ELON
WATCHED = {"elonmusk", "realDonaldTrump", "CallerX", "SolanaFloor"}
DAY = 86400.0


def run(coro):
    return asyncio.run(coro)


def snowflake(ts: float | None = None) -> str:
    """An X post id whose embedded time is `ts` (now by default), so the post is fresh."""
    return str(int((ts or time.time()) * 1000 - 1288834974657) << 22)


def holding(text: str):
    """A trader holding MINT from @elonmusk's post, after @elonmusk then posts `text`."""
    t = S.make(guard=True)[0]
    run(t.try_buy(MINT, "@elonmusk tweeted it", signal="@elonmusk"))
    assert MINT in t.positions
    run(t.on_tweet(S.tweet(ELON, text)))
    return t


# ── hack admissions typed on a phone, and "I've been hacked" ─
@pytest.mark.parametrize("text", [
    "That wasn’t me. Don’t buy.",          # smart punctuation (iOS / macOS): U+2019
    "Don’t buy the coin I posted",
    "donʼt buy",                                 # modifier letter apostrophe
    "DON＇T BUY",                                 # fullwidth apostrophe
    "I’ve been hacked",
    "I've been hacked",
    "We've been hacked, ignore the coin",
    "we have been compromised",
    "I’m hacked",
])
def test_phone_typed_and_ive_been_hacked_admissions_sell(text):
    assert hack_report(text, "elonmusk", WATCHED).handles == ["elonmusk"]
    assert hack_report(text, "elonmusk", WATCHED).kind == "first_person"
    t = holding(text)
    assert MINT not in t.positions and t.hackguard.compromised("elonmusk")
    assert any(e.kind == "HALT" for e in t.events)


def test_admission_normalising_changes_nothing_else():
    # an explicit first-person phrase still wins over naming someone else (step 1)
    r = hack_report("I’ve been hacked, so was @realDonaldTrump", "elonmusk", WATCHED)
    assert (r.kind, r.handles) == ("first_person", ["elonmusk"])
    # a report about another account stays a report about it: the apostrophe sits after the @handle
    r = hack_report("@realDonaldTrump’s account was hacked", "elonmusk", WATCHED)
    assert (r.kind, r.handles) == ("third_party", ["realDonaldTrump"])
    # the frozen vocabulary itself is unchanged (SPEC 2.8): the text is normalised, not the list
    assert ADMISSIONS.search("don't buy") and not ADMISSIONS.search("don’t buy")
    # nothing hack-like: no report, the position stays
    assert hack_report("I’ve been buying this one", "elonmusk", WATCHED).kind == "none"
    assert MINT in holding("I’ve been buying this one").positions


# ── retweets are not the account's own post ──────────────────
def _retweet_body(text: str, refs=True) -> dict:
    body = {"id": snowflake(), "author_id": ELON, "text": text}
    if refs:
        body["referenced_tweets"] = [{"type": "retweeted", "id": "1"}]
    return body


def test_webhook_retweet_is_not_bought_as_the_accounts_own_post():
    shill = f"RT @randomshiller: next 100x CA {MINT}"
    for tw in (tweet_from_v2({"data": _retweet_body(shill)}),
               tweet_from_v2({"data": _retweet_body(shill, refs=False)})):     # the documented webhook body has no refs
        assert tw.is_retweet and not tw.is_reply
        t = S.make(guard=True)[0]
        run(t.on_tweet(tw))
        assert MINT not in t.positions and not t.events
        ok, why = t.celebs.accept(tw)
        assert not ok and "retweet" in why


def test_retweeted_hack_admission_marks_nobody():
    t = S.make(guard=True)[0]
    run(t.try_buy(MINT, "@elonmusk tweeted it", signal="@elonmusk"))
    run(t.on_tweet(tweet_from_v2({"data": _retweet_body("RT @someone: my account was hacked, don't buy", refs=False)})))
    assert MINT in t.positions and not t.hackguard.compromised("elonmusk")


def test_quotes_and_own_posts_still_count():
    quote = tweet_from_v2({"data": {"id": snowflake(), "author_id": ELON, "text": f"this one {MINT}",
                                    "referenced_tweets": [{"type": "quoted", "id": "1"}]}})
    own = tweet_from_v2({"data": {"id": snowflake(), "author_id": ELON, "text": f"RTX on, CA {MINT}"}})
    for tw in (quote, own):
        assert not tw.is_retweet
        t = S.make(guard=True)[0]
        run(t.on_tweet(tw))
        assert MINT in t.positions


# ── links: X shows every link as a t.co short link ───────────
def _stream_line(text: str, urls: list[str], note: dict | None = None) -> dict:
    d = {"id": snowflake(), "author_id": ELON, "text": text,
         "entities": {"urls": [{"url": "https://t.co/AbC123xyz", "expanded_url": u, "display_url": u[8:30]}
                               for u in urls]}}
    if note:
        d["note_tweet"] = note
    return {"data": d}


def test_stream_asks_for_the_links():
    assert "entities" in XFilteredStream.PARAMS["tweet.fields"].split(",")


def test_link_only_coin_post_is_bought():
    tw = tweet_from_v2(_stream_line("it's live: https://t.co/AbC123xyz", [f"https://pump.fun/coin/{MINT}"]))
    assert tw.text == "it's live: https://t.co/AbC123xyz"          # the hack checks read the post as written
    assert tw.links == [f"https://pump.fun/coin/{MINT}"]
    assert extract_coins(tw.text).mints == [] and extract_coins(tw.text, tw.links).mints == [MINT]
    t = S.make(guard=True)[0]
    run(t.on_tweet(tw))
    assert MINT in t.positions
    # a chart link beside it is not taken for a second coin (no second buy, no second coin post on record)
    tw = tweet_from_v2(_stream_line("live https://t.co/a https://t.co/b",
                                    [f"https://dexscreener.com/solana/{MINT2}", f"https://pump.fun/coin/{MINT}"]))
    t = S.make(guard=True)[0]
    run(t.on_tweet(tw))
    assert set(t.positions) == {MINT} and {m for _, m in t.hackguard._history("elonmusk")} == {MINT}


def test_long_post_links_and_order():
    note = {"text": "a long post ... https://t.co/y",
            "entities": {"urls": [{"url": "https://t.co/y", "expanded_url": f"https://birdeye.so/token/{MINT2}"}]}}
    tw = tweet_from_v2(_stream_line("a long po… https://t.co/x", [f"https://gmgn.ai/sol/token/{MINT}"], note))
    assert set(tw.links) == {f"https://gmgn.ai/sol/token/{MINT}", f"https://birdeye.so/token/{MINT2}"}
    assert set(extract_coins(tw.text, tw.links).mints) == {MINT, MINT2}
    # an address written in the post comes first: links cannot push it out of the two that are tried
    assert extract_coins(f"CA {MINT2}", [f"https://pump.fun/coin/{MINT}"]).mints == [MINT2, MINT]
    # chart links name a pool (or a lowercased address), not a coin: from links they add nothing
    chart = [f"https://dexscreener.com/solana/{MINT2}", f"https://photon-sol.tinyastro.io/en/lp/{MINT2}",
             f"https://dexscreener.com/solana/{MINT.lower()}"]
    assert extract_coins(f"CA {MINT}", chart).mints == [MINT] and extract_coins("chart", chart).mints == []
    # a link to a site that is not a coin page adds nothing, and the same coin twice counts once
    assert extract_coins("gm", [f"https://example.com/{MINT2}", f"https://pump.fun/coin/{MINT}",
                                f"https://pump.fun/{MINT}"]).mints == [MINT]
    # odd payloads from a webhook relay do not break the parser
    for ents in (None, [], {"urls": None}, {"urls": [None, {"expanded_url": None}, "x"]}):
        d = {"id": snowflake(), "author_id": ELON, "text": "gm", "entities": ents}
        assert tweet_from_v2({"data": d}).links == []


def test_links_in_a_hack_report_are_journaled_not_bought():
    t = S.make(guard=True)[0]
    tw = tweet_from_v2(_stream_line("@realDonaldTrump was hacked, ignore https://t.co/AbC123xyz",
                                    [f"https://pump.fun/coin/{MINT}"]))
    run(t.on_tweet(tw))
    assert MINT not in t.positions
    assert any(e.kind == "SKIP" and "hacked account" in e.detail for e in t.events)


# ── holder data missing from the safety report: fail closed ──
def test_missing_holder_list_or_count_fails_closed():
    sc = L.checker()
    clean = L.report()
    assert sc.evaluate_solana(clean).ok
    three = [{"owner": f"w{i}", "pct": 12} for i in range(3)]
    assert sc.evaluate_solana(L.report(topHolders=three)).codes == ["safety.single_holder", "safety.top10"]
    for over in ({"topHolders": None}, {"topHolders": []}, {"totalHolders": None}, {"totalHolders": 0}):
        v = sc.evaluate_solana(L.report(**over))
        assert not v.ok and v.codes == ["safety.holders_unknown"], over
        assert "fail closed" in v.reasons[0]
    for key in ("topHolders", "totalHolders"):
        rep = L.report()
        del rep[key]
        assert sc.evaluate_solana(rep).codes == ["safety.holders_unknown"], key
    v = sc.evaluate_solana(L.report(topHolders=None, totalHolders=None))
    assert v.codes == ["safety.holders_unknown"] and len(v.reasons) == 2
    # a list that is present and holds only pools and lockers is fine
    assert sc.evaluate_solana(L.report(topHolders=[{"owner": "POOL", "pct": 60}])).ok
    # the holder count is only needed while a minimum is set
    assert L.checker(min_holders=0).evaluate_solana(L.report(totalHolders=None)).ok
    # the real reports carry both: their codes are unchanged
    assert sc.evaluate_solana(L.wif()).codes == ["safety.single_holder", "safety.top10"]
    assert sc.evaluate_solana(L.young()).codes == L.YOUNG_CODES
    assert SAFETY_CODES.index("safety.holders_unknown") < SAFETY_CODES.index("safety.holders")


# ── rug watch: a whale's starting balance as the RPC reads it ─
def _watch():
    alerts = []

    async def on_alert(mint, why):
        alerts.append(why)

    async def no_dev(owner, mint):
        return {}
    w = RugWatch(S.CFG["rugwatch"], on_alert)
    w._token_accounts = no_dev
    return w, alerts


def test_whale_start_balance_matches_the_rpc_reading():
    w, alerts = _watch()
    rep = L.wif()                                     # two rows carry a uiAmount above amount / 10**decimals
    run(w.start(MINT, rep))
    whales = [h for h in people_holders(rep)[:10] if h.get("address")]
    assert any(abs(h["uiAmount"] - h["amount"] / 10 ** h["decimals"]) > 1 for h in whales)
    for h in whales:                                  # nobody sold: the RPC reports the same balance
        run(w.on_balance(h["address"], h["amount"] / 10 ** h["decimals"]))
    assert not alerts and all(x.sold_fraction() == 0 for x in w.watched.values())


def test_no_false_whale_dump_from_a_wrong_ui_amount():
    w, alerts = _watch()
    rep = {"creator": None, "token": {"supply": 10 ** 9 * 10 ** 6, "decimals": 6},
           "topHolders": [{"owner": "w0", "address": "acct0", "pct": 12, "amount": 120_000_000 * 10 ** 6,
                           "decimals": 6, "uiAmount": 240_000_000.0, "uiAmountString": "120000000"}]}
    run(w.start(MINT, rep))
    run(w.on_balance("acct0", 120_000_000.0))         # unchanged balance
    assert not alerts
    run(w.on_balance("acct0", 60_000_000.0))          # a real sale of half the bag: 6% of supply
    assert alerts and "whales dumping" in alerts[0]
    # without amount and decimals the string form is used, then the number
    w, alerts = _watch()
    rows = [{"owner": "a", "address": "s", "pct": 3, "uiAmountString": "10", "uiAmount": 20.0},
            {"owner": "b", "address": "n", "pct": 3, "uiAmount": 20.0}]
    run(w.start(MINT, {"creator": None, "token": {}, "topHolders": rows}))
    assert w.watched["s"].start_amount == 10 and w.watched["n"].start_amount == 20


# ── the daily prune keeps off the event loop ─────────────────
def _old_rows(cj, clock, n):
    """n repeat sightings (not first, not bought) recorded at T0, plus one first sighting."""
    first = cj.record(C.cand(mint="MintAAA"))
    for i in range(n):
        clock.t += 1
        cj.record(C.cand(mint="MintAAA", decision="skip", gates=(f"trip.cost{i}",)))
    return first


def test_prune_finds_rows_by_reading_and_deletes_in_short_batches(tmp_path, monkeypatch):
    clock = C.Clock()
    cj = C.journal(tmp_path, clock)
    _old_rows(cj, clock, 5)
    later = C.T0 + 100 * DAY
    # nothing to delete: the prune reads only, so a write lock held elsewhere (a trade-side write) does not stop it
    other = sqlite3.connect(cj.file, isolation_level=None, timeout=0)
    other.execute("BEGIN IMMEDIATE")
    cj.db.execute("PRAGMA busy_timeout = 50")
    try:
        assert cj.prune(C.T0 + DAY) == 0
    finally:
        other.execute("ROLLBACK")
        other.close()
    # rows to delete: each DELETE carries at most PRUNE_BATCH of them (a short write lock each)
    import ctmc.candidates as cands
    monkeypatch.setattr(cands, "PRUNE_BATCH", 2)
    deletes: list[str] = []
    cj.db.set_trace_callback(lambda sql: deletes.append(sql) if sql.startswith("DELETE FROM candidates") else None)
    assert cj.prune(later) == 5
    cj.db.set_trace_callback(None)
    assert len(deletes) == 3
    assert C.total(cj) == 1 and cj.prune(later) == 0


def test_tracker_prunes_in_a_thread_on_a_connection_of_its_own(tmp_path, monkeypatch):
    clock = C.Clock()
    cj = C.journal(tmp_path, clock)
    _old_rows(cj, clock, 3)
    clock.t = C.T0 + 100 * DAY
    tracker = outcomes.OutcomeTracker(cj, C.Feed(clock), cj.cfg, clock=clock)
    seen: dict = {}

    def spy(file, cfg, now):
        seen.update(thread=threading.get_ident(), file=file, now=now)
        return prune_file(file, cfg, now)

    class Stop(Exception):
        pass

    async def step() -> int:
        return 0

    async def nap(seconds):
        raise Stop

    monkeypatch.setattr(tracker, "step", step)
    monkeypatch.setattr(cj, "prune", lambda now: pytest.fail("pruned on the event loop's connection"))
    monkeypatch.setattr(outcomes, "prune_file", spy)
    monkeypatch.setattr(outcomes, "asyncio", types.SimpleNamespace(sleep=nap, to_thread=asyncio.to_thread))
    with pytest.raises(Stop):
        run(tracker.run())
    assert seen["thread"] != threading.get_ident() and seen["file"] == cj.file and seen["now"] == clock.t
    assert C.total(cj) == 1                           # the repeats went; the journal's own connection still works
    cj.put("still", "open")
    assert cj.get("still") == "open"


def test_prune_file_and_in_memory_journal(tmp_path):
    clock = C.Clock()
    cj = C.journal(tmp_path, clock)
    _old_rows(cj, clock, 2)
    assert prune_file(cj.file, cj.cfg, C.T0 + 100 * DAY) == 2 and C.total(cj) == 1
    mem = CandidateJournal(":memory:", cj.cfg, clock)          # no second connection: pruned in place
    clock.t = C.T0
    _old_rows(mem, clock, 2)
    clock.t = C.T0 + 100 * DAY
    assert run(outcomes.OutcomeTracker(mem, C.Feed(clock), mem.cfg, clock=clock)._housekeeping(clock.t)) == 2
