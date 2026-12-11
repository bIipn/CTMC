"""Hack guard: the day after a first coin post, graded hack reports, account states, removed posts, account kinds.

All offline. Accounts ("Zed", "Cal") and coins ("MintAAA") are made-up names, never real addresses.
"""
from __future__ import annotations

import json
from pathlib import Path

from ctmc import config
from ctmc.feeds.twitter import CelebrityFilter
from ctmc.signals.hackguard import ADMISSIONS, COMPROMISE, FIRST_PERSON, HackGuard, HackReport, hack_report
from ctmc.signals.postbuy import tweet_gone
from ctmc.storage import Store

CFG = config.load(Path(__file__).parents[1] / "config.yaml")
RULES = dict(CFG["hackguard"])
HOUR = 3600.0
START = 1_000_000.0
WATCHED = {"a", "b"}                       # watched accounts; "c" is not watched
FIRST_EVER = "first coin @Zed has ever posted (out of character)"


class Clock:
    def __init__(self, t: float = START) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def guard(store=None, **changed) -> tuple[HackGuard, Clock]:
    clock = Clock()
    return HackGuard(dict(RULES, **changed), store, clock), clock


def post(g: HackGuard, handle: str, mint: str, text: str = "gm", **kw):
    """What the engine does with a coin post: ask the guard, then remember the post - bought or not."""
    verdict = g.assess(handle, text, mint, **kw)
    g.record_coin_post(handle, mint)
    return verdict


def report(text: str, speaker: str = "a", watched=WATCHED, **kw) -> tuple[str, list[str]]:
    r = hack_report(text, speaker, watched, **kw)
    assert isinstance(r, HackReport)
    return r.kind, r.handles


# ── the day after an account's first coin post ───────────────
def test_repeat_of_first_coin_is_still_caution():
    g, clock = guard()
    assert post(g, "Zed", "MintAAA").level == "caution"
    clock.t += 300
    again = g.assess("Zed", "gm", "MintAAA")                    # the same coin five minutes later
    assert again.level == "caution" and again.scale == 0.25 and "@Zed" in again.reasons[0]
    assert not g.compromised("Zed")
    clock.t = START + 23 * HOUR
    assert g.assess("Zed", "gm", "MintAAA").level == "caution"  # the whole first day
    clock.t = START + 25 * HOUR
    assert g.assess("Zed", "gm", "MintAAA").level == "ok"       # after it the account is judged as before

    # whether or not the first post was bought: here it was refused for its wording
    g, clock = guard()
    assert post(g, "Zed", "MintAAA", "presale is live").level == "block"
    clock.t += 300
    assert g.assess("Zed", "gm", "MintAAA").level == "caution"                  # a clean repeat is not full size
    assert g.assess("Zed", "presale is live", "MintAAA").level == "block"       # and never milder than the first
    assert g.assess("Zed", "gm", "MintAAA", pool_age_minutes=5).score == 3      # scored like the first post

    # "at least caution" holds whatever the score settings say
    g, clock = guard(caution_score=3)
    post(g, "Zed", "MintAAA")
    clock.t += 300
    again = g.assess("Zed", "gm", "MintAAA")
    assert (again.level, again.score) == ("caution", 2)


def test_second_mint_inside_block_window_marks_compromised():
    g, clock = guard()
    post(g, "Zed", "MintAAA")
    clock.t += 2 * HOUR                                         # well past the one-hour burst rule
    v = post(g, "Zed", "MintBBB")
    assert v.level == "block" and v.scale == 0.0 and g.compromised("Zed")
    assert "second, different coin" in v.reasons[0] and "@Zed" in v.reasons[0]
    assert g.assess("Zed", "gm", "MintAAA").level == "block"    # compromised: nothing it posts is bought

    g, clock = guard()
    post(g, "Zed", "MintAAA")
    clock.t += 5.9 * HOUR
    assert g.assess("Zed", "gm", "MintBBB").level == "block"    # the window is hackguard.episode_block_hours
    g, clock = guard(episode_block_hours=1.5)
    post(g, "Zed", "MintAAA")
    clock.t += 2 * HOUR
    assert g.assess("Zed", "gm", "MintBBB").level == "caution" and not g.compromised("Zed")

    # "different" means not yet in the post history: after the owner's /unblock the coin already
    # judged is held at caution, while a coin never seen before marks the account again
    g, clock = guard()
    post(g, "Zed", "MintAAA")
    clock.t += 2 * HOUR
    assert post(g, "Zed", "MintBBB").level == "block" and g.compromised("Zed")
    clock.t += 1.5 * HOUR                                       # outside the one-hour burst window
    assert g.unblock("Zed") and not g.compromised("Zed")
    assert g.assess("Zed", "gm", "MintBBB").level == "caution" and not g.compromised("Zed")
    assert g.assess("Zed", "gm", "MintCCC").level == "block" and g.compromised("Zed")


def test_second_mint_later_in_episode_is_caution():
    g, clock = guard()
    post(g, "Zed", "MintAAA")
    clock.t += 7 * HOUR
    v = post(g, "Zed", "MintBBB")
    assert v.level == "caution" and not g.compromised("Zed")
    clock.t += 2 * HOUR
    assert g.assess("Zed", "gm", "MintBBB").level == "caution"                  # that coin again
    assert g.assess("Zed", "gm", "MintCCC").level == "caution"                  # a third one, same day
    assert g.assess("Zed", "airdrop for holders", "MintCCC").level == "block"   # wording still counts on top
    assert not g.compromised("Zed")
    clock.t = START + 25 * HOUR                                 # hackguard.first_post_episode_hours is over
    v = g.assess("Zed", "gm", "MintDDD")
    assert (v.level, v.score, v.reasons) == ("ok", 0, [])

    g, clock = guard(first_post_episode_hours=3, episode_block_hours=1)
    post(g, "Zed", "MintAAA")
    clock.t += 2 * HOUR
    assert g.assess("Zed", "gm", "MintBBB").level == "caution"
    clock.t += 2 * HOUR
    assert g.assess("Zed", "gm", "MintBBB").level == "ok"


def test_episode_survives_restart(tmp_path):
    clock = Clock()
    store = Store(tmp_path / "state.sqlite")
    post(HackGuard(RULES, store, clock), "Zed", "MintAAA")
    clock.t += 2 * HOUR
    again = HackGuard(RULES, Store(tmp_path / "state.sqlite"), clock)           # a restart: new objects, same file
    assert again.assess("Zed", "gm", "MintAAA").level == "caution"
    assert again.assess("Zed", "gm", "MintBBB").level == "block" and again.compromised("Zed")
    keys = {r[0] for r in store.db.execute("SELECT key FROM kv")}
    assert keys == {"coinposts:zed", "compromised:zed"}         # read from the post history, no key of its own

    g, clock = guard()                                          # without a store it lives in that object only
    post(g, "Zed", "MintAAA")
    clock.t += 2 * HOUR
    assert g.assess("Zed", "gm", "MintAAA").level == "caution" and g.store is None
    assert HackGuard(RULES, None, clock).assess("Zed", "gm", "MintAAA").reasons == [FIRST_EVER]


def test_caller_second_coin_is_not_an_episode():
    g, clock = guard()
    first = post(g, "Cal", "MintAAA", posts_coins=True)
    clock.t += 2 * HOUR
    second = g.assess("Cal", "gm", "MintBBB", posts_coins=True)
    for v in (first, second, g.assess("Cal", "gm", "MintAAA", posts_coins=True)):
        assert (v.level, v.score, v.reasons) == ("ok", 0, [])
    assert not g.compromised("Cal")
    assert g.assess("Cal", "gm", "MintBBB", posts_coins=False).level == "block"   # the same history, not a coin poster

    g, clock = guard()                                          # the one-hour burst rule is unchanged for callers
    for i in range(4):
        g.record_coin_post("Cal", f"Mint{i}")
    assert g.assess("Cal", "gm", "MintZZZ", posts_coins=True).level == "block" and g.compromised("Cal")


def test_assess_without_kind_unchanged():
    """Outside an episode and without a state: level, score and wording as before this change."""
    def same(v, level, score, reasons):
        assert (v.level, v.score, v.reasons) == (level, score, reasons)

    g, clock = guard()
    same(g.assess("Zed", "gm", "MintAAA"), "caution", 2, [FIRST_EVER])
    same(g.assess("Zed", "gm", "MintAAA", pool_age_minutes=12), "caution", 3, [FIRST_EVER, "coin launched 12 min ago"])
    same(g.assess("Zed", "presale is live", "MintAAA"), "block", 5, ["scam wording: presale", FIRST_EVER])
    same(g.assess("Zed", "gm", "MintAAA", False, None, None), "caution", 2, [FIRST_EVER])   # kind=None is the default

    g.record_coin_post("Zed", "MintAAA")                        # a coin posted a month ago: no episode
    clock.t += 30 * 24 * HOUR
    same(g.assess("Zed", "gm", "MintAAA"), "ok", 0, [])
    same(g.assess("Zed", "gm", "MintBBB", pool_age_minutes=5), "ok", 0, [])
    same(g.assess("Zed", "giveaway time", "MintBBB"), "caution", 2, ["scam wording: giveaway"])
    g.record_coin_post("Zed", "MintBBB")
    clock.t += 600
    same(g.assess("Zed", "gm", "MintCCC"), "block", 0,
         ["@Zed posted 2 different coins within an hour — classic hacked-account pattern"])
    assert g.compromised("Zed")
    same(g.assess("Zed", "gm", "MintCCC"), "block", 0, ["@Zed looks compromised — not buying anything it posts for now"])

    g, clock = guard()
    same(g.assess("Cal", "gm", "MintAAA", posts_coins=True, pool_age_minutes=3), "ok", 0, [])
    same(g.assess("Cal", "connect wallet to claim your tokens", "MintAAA", posts_coins=True), "block", 7,
         ["scam wording: claim your tokens, connect your wallet"])
    for i in range(3):
        g.record_coin_post("Cal", f"Mint{i}")
    same(g.assess("Cal", "gm", "MintZZZ", posts_coins=True), "ok", 0, [])
    g.record_coin_post("Cal", "Mint3")
    same(g.assess("Cal", "gm", "MintZZZ", posts_coins=True), "block", 0,
         ["@Cal posted 5 different coins within an hour — classic hacked-account pattern"])

    # the old vocabulary and admission() are untouched
    assert ADMISSIONS.pattern == (
        r"\b(i was hacked|i got hacked|we (were|got) hacked|hacked my|"
        r"(my|our) (x |twitter )?account (was|got|has been|is|had been) (hacked|compromised)|"
        r"not me|wasn'?t me|don'?t buy|do not buy|fake (token|coin)|scam (token|coin)|"
        r"ignore (the|my) (last|previous)|unauthori[sz]ed (post|tweet|access)|lost access|"
        r"someone (got|gained) access)\b")
    g, clock = guard()
    assert g.admission("Zed", "don't buy that") and g.compromised("Zed")
    assert not g.admission("Cal", "lol @someone got hacked again") and not g.compromised("Cal")


def test_platform_limit_is_one():
    g, clock = guard()
    g.record_coin_post("Plat", "MintAAA")
    clock.t += 600
    assert g.assess("Plat", "gm", "MintBBB", posts_coins=True).level == "ok"                   # as before: four an hour
    assert g.assess("Plat", "gm", "MintBBB", posts_coins=True, kind="trader").level == "ok"    # traders keep that
    assert not g.compromised("Plat")
    v = g.assess("Plat", "gm", "MintBBB", posts_coins=True, kind="platform")
    assert v.level == "block" and g.compromised("Plat") and "2 different coins within an hour" in v.reasons[0]

    g, clock = guard()                                          # a person who is marked as a coin poster: one as well
    g.record_coin_post("Zed", "MintAAA")
    assert g.assess("Zed", "gm", "MintBBB", posts_coins=True, kind="person").level == "block"

    g, clock = guard(burst_limits={"trader": 2})                # the table decides when it has the kind ...
    g.record_coin_post("Cal", "MintAAA")
    assert g.assess("Cal", "gm", "MintCCC", posts_coins=True, kind="trader").level == "ok"
    assert g.assess("Cal", "gm", "MintCCC", posts_coins=True, kind="platform").level == "ok"   # ... else the old rule
    g.record_coin_post("Cal", "MintBBB")
    assert g.assess("Cal", "gm", "MintCCC", posts_coins=True, kind="platform").level == "ok"
    assert g.assess("Cal", "gm", "MintCCC", posts_coins=True, kind="trader").level == "block"

    g, clock = guard(burst_limits={"platform": "one"})          # an unreadable limit is the strictest one
    g.record_coin_post("Plat", "MintAAA")
    assert g.assess("Plat", "gm", "MintBBB", posts_coins=True, kind="platform").level == "block"

    celebs = CelebrityFilter(CFG["celebrities"], CFG["twitter"])   # the shipped list
    assert celebs.kind_of("pumpdotfun") == "platform" and celebs.posts_coins("pumpdotfun")
    assert RULES["burst_limits"] == {"person": 1, "platform": 1}


# ── who said what about whom ─────────────────────────────────
def test_first_person_explicit_admission_wins():
    assert report("My account was hacked - do not buy anything posted today") == ("first_person", ["a"])
    assert report("My account was hacked. Also @b was hacked") == ("first_person", ["a"])     # no escape by naming b
    explicit = ["I was hacked", "i got hacked last night", "we were hacked", "We got hacked", "someone hacked my phone",
                "my account was hacked", "our X account got compromised", "my twitter account has been hacked",
                "our account is compromised", "my account had been hacked", "I lost access to this account",
                "someone got access", "someone gained access to the account"]
    for text in explicit:
        assert FIRST_PERSON.search(text) and ADMISSIONS.search(text), text      # a subset of the old vocabulary
        assert report(f"{text} - and @b was hacked too") == ("first_person", ["a"]), text
    for weak in ["don't buy", "that was not me", "fake coin", "unauthorized post", "ignore my last post",
                 "lol @b got hacked again", "the account was hacked"]:
        assert not FIRST_PERSON.search(weak), weak


def test_third_party_report_names_victim_never_speaker():
    kind, handles = report("@b was hacked, don't buy")
    assert kind == "third_party" and handles == ["b"] and "a" not in handles
    assert report("@b has been compromised - do NOT interact") == ("third_party", ["b"])      # no word "hack"
    assert report("lol @c got hacked again") == ("none", [])                                  # c is not watched
    assert report("is @a hacked? no, all good here") == ("none", [])          # naming only yourself is no report
    assert report(".@B and @Dee got hijacked today, @a here", "A", {"a", "b", "Dee", "e"}) == ("third_party", ["b", "Dee"])
    assert report("@b @b @b was sim-swapped") == ("third_party", ["b"])                       # each account once
    assert report("mail me at news@b.io if you were hacked") == ("none", [])                  # not a mention
    assert report("@bb was hacked") == ("none", [])                                           # another account
    assert report("") == ("none", []) and report(None) == ("none", [])


def test_weak_vocabulary_alone_is_first_person_as_today():
    assert report("don't buy this fake coin") == ("first_person", ["a"])
    for text in ["that wasn't me", "ignore my last post", "do not buy", "this is a scam token",
                 "unauthorised tweet, sorry all", "don't buy what @b is selling"]:      # b is named but not reported
        assert ADMISSIONS.search(text) and report(text) == ("first_person", ["a"]), text
    for text in ["gm, love doge", "new coin just dropped", "@b is early on this one"]:
        assert report(text) == ("none", []), text
    g, _ = guard()                                              # the same posts admission() answers today
    for text in ["don't buy this fake coin", "gm, love doge", "My account was hacked"]:
        assert (report(text)[0] == "first_person") == g.admission("a", text), text


def test_compromise_word_boundaries_and_distance():
    for text in ["see you at the @b hackathon", "@b shared a life hack"]:
        assert report(text) == ("none", []), text
    for word in ["hacked", "HACKED", "compromised", "hijacked", "sim swap", "SIM-swapped", "simswapped",
                 "taken over", "unauthorised post", "unauthorized tweet", "unauthorized access"]:
        assert COMPROMISE.search(f"looks {word} to me"), word
        assert report(f"@b {word}") == ("third_party", ["b"]), word
    for word in ["hackathon", "life hack", "hacker", "hacks", "uncompromised", "unauthorized biography",
                 "taken overall", "hackedness"]:
        assert not COMPROMISE.search(f"a {word} b"), word

    assert report("@b" + "." * 80 + "hacked") == ("third_party", ["b"])       # the word may stand 80 characters away
    assert report("@b" + "." * 81 + "hacked") == ("none", [])
    assert report("hacked" + "." * 80 + "@b") == ("third_party", ["b"])       # before the name or after it
    assert report("hacked" + "." * 81 + "@b") == ("none", [])
    assert report("@b" + "." * 30 + "hacked", window=10) == ("none", [])
    assert report("@b" + "." * 300 + "hacked", window=300) == ("third_party", ["b"])
    assert report("@b" + "." * 80 + "hacked", window=None) == ("third_party", ["b"])     # not a number: 80 is used
    assert report("@b" + "." * 81 + "hacked", window="wide") == ("none", [])
    far, near = "@b " + "x" * 90, " and @Dee was hacked"                      # only the account next to the word
    assert report(far + near, "a", {"a", "b", "Dee"}) == ("third_party", ["Dee"])
    assert RULES["report_window_chars"] == 80


# ── block and caution: reported by someone else ──────────────
def test_block_and_caution_expire_extend_and_unblock(tmp_path):
    clock = Clock()
    store = Store(tmp_path / "state.sqlite")
    g = HackGuard(RULES, store, clock)
    assert g.state("Vic") == "" and store.get("hackstate:vic") is None
    assert g.caution("Vic", 2, "reported hacked", by="Cal") is True and g.state("Vic") == "caution"
    assert g.block("Vic", 2, "reported hacked", by="Celeb") is True and g.state("vic") == "block"   # block wins
    saved = store.get("hackstate:vic")                          # kept in the store ...
    assert saved[:4] == [START + 2 * HOUR, "block", "reported hacked", "Celeb"]
    assert HackGuard(RULES, Store(tmp_path / "state.sqlite"), clock).state("Vic") == "block"   # ... for the next start

    clock.t = START + HOUR
    assert g.block("Vic", 2, "again", by="Other") is True       # a further report extends it: the later end counts
    assert g.block("Vic", 0.5, "short", by="Third") is True     # and a shorter one never cuts it
    assert g.assess_origin("Vic").reasons == ["@Vic is blocked for now — again (by @Other)"]   # nor its reason
    clock.t = START + 3 * HOUR - 1
    assert g.state("Vic") == "block"
    clock.t = START + 3 * HOUR + 1
    assert g.state("Vic") == ""                                 # over: nothing left, here or after a restart
    assert HackGuard(RULES, Store(tmp_path / "state.sqlite"), clock).state("Vic") == ""

    g.block("Vic", 1, "reported hacked", by="Celeb2")           # a caution that outlasts a block stays a caution
    g.caution("Vic", 3, "reported hacked", by="Cal2")
    assert g.state("Vic") == "block"
    clock.t += 2 * HOUR
    assert g.state("Vic") == "caution"
    assert HackGuard(RULES, Store(tmp_path / "state.sqlite"), clock).state("Vic") == "caution"
    clock.t += 2 * HOUR
    assert g.state("Vic") == ""

    g.block("Vic", 2, "reported hacked", by="Celeb3")
    g.mark_compromised("Vic", "test")
    assert g.unblock("@Vic") is True                            # the owner's /unblock, with or without the @
    assert g.state("Vic") == "" and not g.compromised("Vic")
    fresh = HackGuard(RULES, Store(tmp_path / "state.sqlite"), clock)
    assert fresh.state("Vic") == "" and not fresh.compromised("Vic")            # cleared in the store too
    assert g.unblock("Vic") is False and g.unblock("") is False                 # nothing left to clear

    mem, clock = guard()                                        # without a store: the same, in memory
    assert mem.block("Vic", 2, "reported hacked", by="Celeb") and mem.state("Vic") == "block"
    mem.mark_compromised("Vic", "test")
    assert mem.unblock("Vic") and mem.state("Vic") == "" and not mem.compromised("Vic")
    assert mem.block("", 2, "nobody") is False and mem.caution("Vic", 0, "no time") is False and mem.state("Vic") == ""


def test_same_speaker_cannot_renew_within_a_day(tmp_path):
    clock = Clock()
    store = Store(tmp_path / "state.sqlite")
    g = HackGuard(RULES, store, clock)
    assert g.caution("Vic", 2, "reported hacked", by="Cal") is True
    before = json.dumps(store.get("hackstate:vic"))
    clock.t = START + HOUR
    assert g.caution("Vic", 2, "reported hacked", by="cal") is False            # same speaker, any spelling
    assert g.block("Vic", 2, "reported hacked", by="@Cal") is False             # nor a stronger state
    assert json.dumps(store.get("hackstate:vic")) == before                     # nothing changed
    clock.t = START + 2 * HOUR + 1
    assert g.state("Vic") == ""
    assert g.caution("Vic", 2, "reported hacked", by="Cal") is False and g.state("Vic") == ""   # not even once it lapsed
    restarted = HackGuard(RULES, Store(tmp_path / "state.sqlite"), clock)
    assert restarted.caution("Vic", 2, "reported hacked", by="Cal") is False and restarted.state("Vic") == ""

    assert g.caution("Vic", 2, "reported hacked", by="Other") is True           # somebody else may
    assert g.caution("Eve", 2, "reported hacked", by="Cal") is True             # and Cal about another account
    assert g.unblock("Vic") is True                                             # the owner's /unblock holds ...
    assert g.caution("Vic", 2, "reported hacked", by="Other") is False and g.state("Vic") == ""   # ... against both

    clock.t = START + 24 * HOUR + 1                             # a day after Cal's report counts again
    assert g.caution("Vic", 2, "reported hacked", by="Cal") is True and g.state("Vic") == "caution"
    assert g.caution("Vic", 2, "more", by="Cal") is False
    assert g.block("Vic", 2, "no speaker named") is True and g.block("Vic", 2, "no speaker named") is True


def test_state_reaches_assess_and_assess_origin():
    g, clock = guard()
    g.record_coin_post("Vic", "MintAAA")                        # an account with an old coin post: normally "ok"
    clock.t += 30 * 24 * HOUR
    assert g.assess("Vic", "gm", "MintBBB").level == "ok" and g.assess_origin("Vic").level == "ok"

    g.caution("Vic", 2, "reported hacked", by="Cal")
    v = g.assess("Vic", "gm", "MintBBB")
    assert v.level == "caution" and v.scale == 0.25 and "@Vic" in v.reasons[-1] and "@Cal" in v.reasons[-1]
    assert g.assess("Vic", "airdrop and giveaway", "MintBBB").level == "block"  # at least caution, more if earned
    origin = g.assess_origin("@Vic")
    assert origin.level == "caution" and origin.reasons == v.reasons[-1:]

    g.block("Vic", 2, "reported hacked", by="Celeb")
    v = g.assess("Vic", "gm", "MintBBB")
    assert v.level == "block" and "@Celeb" in v.reasons[0]
    assert not g.compromised("Vic")                             # a report alone never marks the account
    assert g.assess_origin("Vic").level == "block" and not g.compromised("Vic")
    clock.t += 2 * HOUR + 1                                     # both lapse: back to normal, nothing was marked
    assert g.assess("Vic", "gm", "MintBBB").level == "ok" and g.assess_origin("Vic").level == "ok"

    g.mark_compromised("Vic", "test")                           # compromised blocks the origin check as well
    v = g.assess_origin("Vic")
    assert v.level == "block" and "compromised" in v.reasons[0]
    for nobody in ("", None, "Stranger"):
        v = g.assess_origin(nobody)
        assert (v.level, v.reasons) == ("ok", [])
    assert g.state("") == "" and g.state(None) == ""


def test_unreadable_state_blocks_until_unblocked(tmp_path):
    store = Store(tmp_path / "state.sqlite")
    store.put("hackstate:vic", {"until": "tomorrow"})           # not what the guard wrote
    store.db.execute("INSERT INTO kv (key, value) VALUES ('hackstate:eve', '[1, ')")
    store.put("hackstate:ann", [START + HOUR, "weird", "", ""])  # a level the guard does not know
    g = HackGuard(RULES, store, Clock())
    for who in ("Vic", "Eve", "Ann"):
        assert g.state(who) == "block" and g.assess(who, "gm", "MintAAA").level == "block"
        assert g.assess_origin(who).level == "block" and not g.compromised(who)
    assert g.unblock("Vic") is True and g.state("Vic") == ""
    again = HackGuard(RULES, Store(tmp_path / "state.sqlite"), Clock())
    assert again.state("Vic") == "" and again.state("Eve") == "block"

    # a damaged compromised mark counts as compromised, and the owner's /unblock can still clear it
    store.put("compromised:bob", "tomorrow")
    store.put("compromised:dan", {"until": START + HOUR})
    store.db.execute("INSERT INTO kv (key, value) VALUES ('compromised:fay', '[1, ')")
    for who in ("Bob", "Dan", "Fay"):
        assert g.compromised(who) and g.assess(who, "gm", "MintAAA").level == "block"
        assert g.assess_origin(who).level == "block"
        assert g.unblock(who) is True and not g.compromised(who)
        assert not HackGuard(RULES, Store(tmp_path / "state.sqlite"), Clock()).compromised(who)


def test_report_block_keeps_the_accounts_own_rules():
    """A block from a report never switches off the burst and first-day rules that mark a hacked account."""
    g, clock = guard()
    g.record_coin_post("Vic", "MintOLD")                        # an old coin post: no first-day episode
    clock.t += 30 * 24 * HOUR
    assert post(g, "Vic", "MintAAA").level == "ok"
    clock.t += 5 * 60
    assert g.block("Vic", 2, "reported hacked", by="Celeb")
    clock.t += 15 * 60
    v = post(g, "Vic", "MintBBB")                               # a second coin inside the hour, during the block
    assert v.level == "block" and g.compromised("Vic") and "2 different coins within an hour" in v.reasons[0]
    clock.t += 2 * HOUR                                         # the block has lapsed, the mark has not
    v = g.assess("Vic", "gm", "MintCCC")
    assert g.state("Vic") == "" and v.level == "block" and "compromised" in v.reasons[0]

    g, clock = guard()                                          # the first-day rule as well
    post(g, "Zed", "MintAAA")
    clock.t += 2 * HOUR
    assert g.block("Zed", 2, "reported hacked", by="Celeb")
    v = post(g, "Zed", "MintBBB")
    assert v.level == "block" and g.compromised("Zed") and "second, different coin" in v.reasons[0]
    clock.t += 3 * HOUR                                         # block over, still inside the first day
    assert g.state("Zed") == "" and g.assess("Zed", "gm", "MintBBB").level == "block"

    g, clock = guard()                                          # a blocked account's own clean repeat: no mark
    post(g, "Zed", "MintAAA")
    clock.t += 600
    assert g.block("Zed", 2, "reported hacked", by="Celeb")
    v = g.assess("Zed", "gm", "MintAAA")
    assert v.level == "block" and "@Celeb" in v.reasons[0] and not g.compromised("Zed")


# ── removed posts ────────────────────────────────────────────
def test_tweet_gone_locked_suspended_withheld_not_auth_errors():
    def problem(title, detail, kind):
        return {"errors": [{"title": title, "detail": detail, "resource_type": "tweet", "resource_id": "123",
                            "type": f"https://api.twitter.com/2/problems/{kind}"}]}

    deleted = problem("Not Found Error", "Could not find tweet with id: [123].", "resource-not-found")
    locked = problem("Authorization Error", "Sorry, you are not authorized to see the Tweet with id: [123].",
                     "not-authorized-for-resource")
    suspended = {"errors": [{"title": "Forbidden", "detail": "User has been suspended: [123]."}]}
    withheld = {"errors": [{"title": "Withheld", "detail": "This post is withheld in your country."}]}
    hidden = {"data": {"id": "123", "text": "gm", "withheld": {"copyright": False, "country_codes": ["XX"]}}}
    for body in (deleted, locked, suspended, withheld, hidden):
        assert tweet_gone(200, body), body
        assert tweet_gone(200, json.dumps(body)), body          # the raw answer text reads the same
    assert tweet_gone(404, None) and tweet_gone(404, "")
    assert tweet_gone(200, {"errors": [{"type": "https://api.twitter.com/2/problems/not-authorized-for-resource"}]})

    for status in (401, 403, 429, 500, 502, 503):               # sign-in trouble, rate limits, outages: never "gone"
        for body in (deleted, locked, suspended, withheld, hidden, None, "suspended", json.dumps(locked),
                     {"title": "Unauthorized", "detail": "Unauthorized", "status": 401}):
            assert not tweet_gone(status, body), (status, body)
    assert not tweet_gone(200, {"data": {"id": "123", "text": "gm"}})
    assert not tweet_gone(200, {"data": {"id": "123", "text": "my last post was withheld, account suspended?"}})
    assert not tweet_gone(200, {"data": {"id": "123"}, "errors": deleted["errors"]})    # the post itself came back
    assert not tweet_gone(200, {"errors": [{"title": "Invalid Request", "detail": "One or more parameters is invalid."}]})
    for unreadable in (None, "", "<html>Not Found - account suspended</html>", "[]", {"errors": "suspended"},
                       {"errors": ["suspended", None]}, {}):
        assert not tweet_gone(200, unreadable), unreadable


# ── what kind of account ─────────────────────────────────────
def test_kind_defaults_from_tier():
    celebs = CelebrityFilter([
        {"handle": "Star", "id": "1"},
        {"handle": "Cal", "id": "2", "tier": "caller"},
        {"handle": "Hound", "id": "3", "tier": "watchdog"},
        {"handle": "Plat", "id": "4", "tier": "caller", "kind": "platform"},
        {"handle": "Desk", "id": "5", "kind": "Trader"},
        {"handle": "Firm", "id": "6", "tier": "caller", "kind": "person"},
        {"handle": "Typo", "id": "7", "tier": "caller", "kind": "robot"},
        {"handle": "Odd", "id": "8", "kind": 7},
    ], {})
    assert celebs.kind_of("Star") == "person" and celebs.kind_of("Hound") == "person"
    assert celebs.kind_of("Cal") == "trader" and celebs.kind_of("CAL") == "trader"
    assert celebs.kind_of("plat") == "platform" and celebs.kind_of("Desk") == "trader"       # an explicit kind wins
    assert celebs.kind_of("Firm") == "person"
    assert celebs.kind_of("Typo") == "trader" and celebs.kind_of("Odd") == "person"          # unknown kind: by tier
    assert celebs.kind_of("Stranger") == "person"
    assert celebs.tier_of("Plat") == "caller" and celebs.posts_coins("Plat")                 # tier and posting unchanged

    shipped = CelebrityFilter(CFG["celebrities"], CFG["twitter"])
    kinds = {c["handle"]: shipped.kind_of(c["handle"]) for c in CFG["celebrities"]}
    assert kinds["pumpdotfun"] == "platform" and kinds["elonmusk"] == "person" and kinds["cobie"] == "trader"
    assert [h for h, k in kinds.items() if k == "platform"] == ["pumpdotfun"]
    assert [c["handle"] for c in CFG["celebrities"] if "kind" in c] == ["pumpdotfun"]
