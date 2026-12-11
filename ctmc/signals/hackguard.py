"""Hacked-account defence.

The classic X rug: a hacker takes over a famous account, launches a token, posts its
contract address, dumps on everyone who buys, and the post is deleted minutes later.

Before a buy (per post):
  scam wording     presale / airdrop / claim / "connect wallet" / telegram invite links / giveaways
  out of character a celebrity who has NEVER posted a coin suddenly posts one
                   (accounts marked posts_coins — callers, founders — are exempt)
  first day        for a day after that first coin post the account stays out of character:
                   the same coin again -> still caution; a second, different coin in the
                   first hours -> compromised; a different coin later that day -> caution
  burst            the same account posts two DIFFERENT coins inside an hour -> compromised
                   (traders who call coins all day: four; platform accounts: one)
  fresh launch     the coin's pool is minutes old AND the post is out of character
  compromised      the account was flagged recently -> nothing it posts is bought
  reported         another watched account says "@x was hacked" -> @x is blocked, or held at
                   caution size, for a couple of hours (block / caution below). Such a report
                   sells nothing (a watchdog's report still does, in the engine), and the
                   account that spoke is never marked. The burst and first-day rules above
                   keep watching @x meanwhile and still mark it compromised.
Levels: ok (normal) · caution (quarter size, watched closely) · block (no buy).

After a buy:
  admission        the account then posts "hacked" / "not me" / "don't buy" / "fake token"
                   -> sell every position that came from it, now
  deletion         the trigger post disappears (ctmc/signals/postbuy.py) -> sell now

Who is a post about? (hack_report)  "my account was hacked" is about the speaker. "@x was
hacked" is about @x. The vague phrases ("don't buy", "not me", "fake coin") count as the
speaker's own, as before.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field

from ctmc.config import DEFAULTS

SCAM_PATTERNS: list[tuple[str, int, str]] = [
    (r"\bpre-?sale\b", 3, "presale"),
    (r"\bair-?drop\b", 3, "airdrop"),
    (r"\bclaim (your|now|here|free)\b|\bclaim\b.*\btokens?\b", 3, "claim your tokens"),
    (r"connect (your )?wallet|wallet ?connect", 4, "connect your wallet"),
    (r"\bwhite-?list\b", 2, "whitelist"),
    (r"\bgive-?away\b", 2, "giveaway"),
    (r"send (me )?\d*\s*(sol|eth|usdc)\b", 4, "asks you to send crypto"),
    (r"t\.me/|telegram\.me/|discord\.gg/", 2, "telegram/discord invite link"),
    (r"first \d{2,5} (holders|buyers|people)", 2, "first-N-holders bait"),
    (r"\b(my|our) (official )?(token|coin|memecoin) is (now )?live\b", 2, "\"my token is live\""),
    (r"\bofficial (token|coin|memecoin)\b", 1, "\"official token\""),
    (r"\b(dm|message) me\b", 2, "DM me"),
    (r"\b(bit\.ly|tinyurl\.com|cutt\.ly|rb\.gy)/", 2, "link shortener"),
]
# FIRST-PERSON only: callers and celebrities talk about OTHER accounts getting hacked all the time
ADMISSIONS = re.compile(
    r"\b(i was hacked|i got hacked|we (were|got) hacked|hacked my|"
    r"(my|our) (x |twitter )?account (was|got|has been|is|had been) (hacked|compromised)|"
    r"not me|wasn'?t me|don'?t buy|do not buy|fake (token|coin)|scam (token|coin)|"
    r"ignore (the|my) (last|previous)|unauthori[sz]ed (post|tweet|access)|lost access|"
    r"someone (got|gained) access)\b", re.I)
# The explicit part of ADMISSIONS: the speaker says in so many words that its OWN account was taken
# (plus "i've / we have been hacked" and "i'm / we are hacked", which ADMISSIONS lacks)
FIRST_PERSON = re.compile(
    r"\b(i was hacked|i got hacked|we (were|got) hacked|hacked my|"
    r"(my|our) (x |twitter )?account (was|got|has been|is|had been) (hacked|compromised)|"
    r"(i|we)('ve| have| had)? been (hacked|compromised)|(i'm|i am|we're|we are) (hacked|compromised)|"
    r"lost access|someone (got|gained) access)\b", re.I)
# Apostrophes a phone or a Mac types instead of ' ("don’t buy"): read as ' by hack_report.
# One character for one, so positions in the text (the report window) do not move.
_APOSTROPHES = str.maketrans({"‘": "'", "’": "'", "ʼ": "'", "＇": "'"})
# Explicit compromise words, whole words only ("hackathon" and "life hack" are not reports)
COMPROMISE = re.compile(
    r"\b(hacked|compromised|hijacked|sim[- ]?swap(ped)?|taken over|unauthori[sz]ed (post|tweet|access))\b", re.I)
_MENTION = re.compile(r"(?<![A-Za-z0-9_@])@([A-Za-z0-9_]{1,15})(?![A-Za-z0-9_])")

RENEW_LOCK_HOURS = 24        # one speaker's report about one account counts once in this long
_NONE = (0.0, "", "")        # (until, reason, by): no block / no caution


@dataclass
class HackVerdict:
    level: str = "ok"                 # ok | caution | block
    score: int = 0
    reasons: list[str] = field(default_factory=list)

    @property
    def scale(self) -> float:
        return {"ok": 1.0, "caution": 0.25, "block": 0.0}[self.level]


@dataclass
class HackReport:
    kind: str = "none"                # none | first_person | third_party
    handles: list[str] = field(default_factory=list)    # first_person: the speaker · third_party: who was named


def scam_score(text: str) -> tuple[int, list[str]]:
    score, why = 0, []
    for pattern, weight, label in SCAM_PATTERNS:
        if re.search(pattern, text, re.I):
            score += weight
            why.append(label)
    return score, why


def _name(handle) -> str:
    """A handle as typed ("@Name ", "name") -> "Name"; anything that is not text -> ""."""
    return handle.strip().lstrip("@") if isinstance(handle, str) else ""


def _number(value, default: float) -> float:
    """A setting as a number; text, nothing or NaN -> the default (a typo must not switch a check off)."""
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and not math.isnan(value)
    return float(value) if ok else float(default)


def _ago(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds < 5400 else f"{seconds / 3600:.0f} h"


def hack_report(text: str, speaker: str, watched: set[str], window: int = 80) -> HackReport:
    """Does this post report a hacked account - and whose? Tested in this order:

    1. an explicit first-person phrase ("my account was hacked")        -> first_person [speaker]
    2. a compromise word within `window` characters of the @handle of
       another watched account ("@x was hacked")                        -> third_party [those accounts]
    3. the vague phrases of ADMISSIONS ("don't buy", "not me", ...)      -> first_person [speaker]
    4. anything else                                                    -> none

    Step 1 comes first, so a hacked account cannot talk its way out by also naming someone
    else; step 2 never returns the speaker. Handles come back as spelled in `watched`.
    Typographic apostrophes count as ' ("wasn’t me", "don’t buy" typed on a phone).
    """
    text = (text or "").translate(_APOSTROPHES)
    if FIRST_PERSON.search(text):
        return HackReport("first_person", [speaker])
    words = [m.span() for m in COMPROMISE.finditer(text)]
    if words:
        reach = _number(window, DEFAULTS["hackguard"]["report_window_chars"])
        names = {_name(h).lower(): h for h in watched}
        names.pop(_name(speaker).lower(), None)
        named: list[str] = []
        for m in _MENTION.finditer(text):
            who = names.get(m.group(1).lower())
            if who is not None and who not in named and \
                    any(max(start - m.end(), m.start() - end, 0) <= reach for start, end in words):
                named.append(who)
        if named:
            return HackReport("third_party", named)
    if ADMISSIONS.search(text):
        return HackReport("first_person", [speaker])
    return HackReport()


def _read_state(raw) -> dict:
    """The stored value of hackstate:<handle> -> a record. Raises when it is not what _save wrote."""
    rec = {"block": _NONE, "caution": _NONE, "said": {}}
    if not raw:
        return rec
    until, level, reason, by = raw[:4]
    more = raw[4] if len(raw) > 4 else {}
    if level in ("block", "caution"):
        rec[level] = (float(until), str(reason), str(by))
    elif level != "":
        raise ValueError(level)
    if more.get("caution"):
        until, reason, by = more["caution"]
        rec["caution"] = (float(until), str(reason), str(by))
    rec["said"] = {str(who): float(ts) for who, ts in (more.get("said") or {}).items()}
    return rec


class HackGuard:
    def __init__(self, rules: dict, store=None, clock=time.time):
        self.r = rules
        self.store = store
        self.clock = clock
        self._posts: dict[str, list[tuple[float, str]]] = {}     # handle -> [(ts, mint)] coin posts
        self._compromised: dict[str, float] = {}                 # handle -> flagged until
        self._states: dict[str, dict] = {}                       # handle -> block / caution record (see _rec)

    # ── memory (SQLite when available, so it survives restarts) ──
    def _history(self, handle: str) -> list[tuple[float, str]]:
        if self.store is not None:
            return [tuple(x) for x in self.store.get(f"coinposts:{handle.lower()}", [])]
        return self._posts.get(handle.lower(), [])

    def record_coin_post(self, handle: str, mint: str) -> None:
        hist = (self._history(handle) + [(self.clock(), mint)])[-50:]
        if self.store is not None:
            self.store.put(f"coinposts:{handle.lower()}", [list(x) for x in hist])
        else:
            self._posts[handle.lower()] = hist

    def mark_compromised(self, handle: str, reason: str) -> None:
        until = self.clock() + self.r.get("compromised_hours", 24) * 3600
        if self.store is not None:
            self.store.put(f"compromised:{handle.lower()}", [until, reason])
        self._compromised[handle.lower()] = until

    def compromised(self, handle: str) -> bool:
        """Flagged and not yet expired. A saved mark that cannot be read counts as flagged (/unblock clears it)."""
        until = self._compromised.get(handle.lower())
        try:
            if until is None and self.store is not None:
                until = (self.store.get(f"compromised:{handle.lower()}") or [0])[0]
            return bool(until and until > self.clock())
        except (TypeError, ValueError, LookupError):
            return True

    # ── every post from a watched account ────────────────────
    def admission(self, handle: str, text: str) -> bool:
        """True if the post says the account was hacked / the coin is fake. Marks it compromised."""
        if ADMISSIONS.search(text or ""):
            self.mark_compromised(handle, "the account itself said it was hacked / the coin is fake")
            return True
        return False

    # ── reported by someone else: blocked, or held at caution size, for a while ──
    def _rec(self, key: str) -> dict:
        """{"block": (until, reason, by), "caution": (until, reason, by), "said": {speaker: when}}.

        Kept in memory and, with a store, in kv["hackstate:<handle>"] as
        [until, level, reason, by, {"caution": [...], "said": {...}}] - the first four describe the
        state in force. Read from the store once per account. A value that cannot be read is a
        block until the owner clears it (fail closed).
        """
        rec = self._states.get(key)
        if rec is None:
            rec = {"block": _NONE, "caution": _NONE, "said": {}}
            if self.store is not None:
                try:
                    rec = _read_state(self.store.get(f"hackstate:{key}"))
                except (ValueError, TypeError, LookupError, AttributeError):
                    rec["block"] = (math.inf, "its saved hack state cannot be read; /unblock clears it", "")
            self._states[key] = rec
        return rec

    def _save(self, key: str, rec: dict) -> None:
        now = self.clock()
        rec["said"] = {who: ts for who, ts in rec["said"].items() if now - ts < RENEW_LOCK_HOURS * 3600}
        self._states[key] = rec
        if self.store is None:
            return
        level = next((lv for lv in ("block", "caution") if rec[lv][0] > now), "")
        until, reason, by = rec[level] if level else _NONE
        more = {"said": rec["said"]}
        if level == "block" and rec["caution"][0] > now:          # a caution that may outlast the block
            more["caution"] = list(rec["caution"])
        self.store.put(f"hackstate:{key}", [until, level, reason, by, more])

    def _active(self, handle) -> tuple[str, str]:
        """(level, the sentence for the log) of the state in force; ("", "") when there is none."""
        name = _name(handle)
        if not name:
            return "", ""
        rec, now = self._rec(name.lower()), self.clock()
        for level, what in (("block", "blocked"), ("caution", "held at caution size")):
            until, reason, by = rec[level]
            if until > now:
                said = f" (by @{by})" if by and f"@{by}".lower() not in reason.lower() else ""
                return level, f"@{name} is {what} for now — {reason or 'reported hacked'}{said}"
        return "", ""

    def _set(self, level: str, handle: str, hours: float, reason: str, by: str) -> bool:
        key, speaker, now = _name(handle).lower(), _name(by).lower(), self.clock()
        length = _number(hours, DEFAULTS["hackguard"]["third_party_block_hours"]) * 3600
        if not key or length <= 0:
            return False
        rec = self._rec(key)
        if speaker and now - rec["said"].get(speaker, -math.inf) < RENEW_LOCK_HOURS * 3600:
            return False                                          # the same speaker again: nothing changes
        if now + length >= rec[level][0]:                         # the later end counts, with its own reason
            rec[level] = (now + length, str(reason), _name(by))
        if speaker:
            rec["said"][speaker] = now
        self._save(key, rec)
        return True

    def block(self, handle: str, hours: float, reason: str, by: str = "") -> bool:
        """Buy nothing that comes from @handle for `hours`. Sells nothing and marks nobody compromised.

        A further report extends it (the later end counts). False, and nothing changes, when the
        same speaker `by` already reported this account in the last 24 hours.
        """
        return self._set("block", handle, hours, reason, by)

    def caution(self, handle: str, hours: float, reason: str, by: str = "") -> bool:
        """Buy what comes from @handle at caution size at most for `hours`. Same rules as block()."""
        return self._set("caution", handle, hours, reason, by)

    def state(self, handle: str) -> str:
        """"block", "caution" or "" - block wins while both run; "" once they have lapsed."""
        return self._active(handle)[0]

    def unblock(self, handle: str) -> bool:
        """The owner says the account is fine: clear block, caution and the compromised mark.

        True when there was something to clear. Who reported it is remembered, so the same
        speaker cannot put the state straight back.
        """
        name = _name(handle)
        if not name or not (self.state(name) or self.compromised(name)):
            return False
        rec = self._rec(name.lower())
        rec["block"] = rec["caution"] = _NONE
        self._save(name.lower(), rec)
        self._compromised.pop(name.lower(), None)
        if self.store is not None:
            self.store.put(f"compromised:{name.lower()}", [0, "cleared by the owner"])
        return True

    # ── a coin post: buy it or not? ──────────────────────────
    def _burst_limit(self, posts_coins: bool, kind: str | None) -> float:
        """How many OTHER coins inside the burst window mean "hacked"."""
        limits = self.r.get("burst_limits")
        if isinstance(limits, dict) and kind in limits:           # person / platform (and trader, if listed)
            return _number(limits[kind], 1)                       # an unreadable limit is the strictest one
        return self.r.get("caller_burst_coins", 4) if posts_coins else 1   # callers post many coins normally

    def _hours(self, key: str) -> float:
        return _number(self.r.get(key), DEFAULTS["hackguard"][key]) * 3600

    def assess(self, handle: str, text: str, mint: str, posts_coins: bool = False,
               pool_age_minutes: float | None = None, kind: str | None = None) -> HackVerdict:
        v = HackVerdict()
        now = self.clock()
        if self.compromised(handle):
            v.level, v.reasons = "block", [f"@{handle} looks compromised — not buying anything it posts for now"]
            return v
        state, said = self._active(handle)
        history = self._history(handle)
        others = {m for ts, m in history
                  if now - ts <= self.r.get("burst_window_minutes", 60) * 60 and m != mint}
        if len(others) >= self._burst_limit(posts_coins, kind):
            self.mark_compromised(handle, "posted several different coins within an hour")
            v.level = "block"
            v.reasons.append(f"@{handle} posted {len(others) + 1} different coins within an hour — classic hacked-account pattern")
            return v
        # The day after an account's first coin post ever (never for accounts that post coins for a living)
        age = now - min(ts for ts, _ in history) if history and not posts_coins else None
        episode = age is not None and age < self._hours("first_post_episode_hours")
        if episode and age < self._hours("episode_block_hours") and mint not in {m for _, m in history}:
            self.mark_compromised(handle, "posted a second, different coin soon after its first coin post ever")
            v.level = "block"
            v.reasons.append(f"@{handle} posted a second, different coin {_ago(age)} after its first coin post ever"
                             " — classic hacked-account pattern")
            return v
        if state == "block":              # reported by someone else: no buy, no mark of its own (the rules above still mark)
            v.level, v.reasons = "block", [said]
            return v
        v.score, found = scam_score(text)
        v.reasons += [f"scam wording: {', '.join(found)}"] if found else []
        first_ever = not posts_coins and not history
        if first_ever or episode:
            v.score += self.r.get("first_coin_post_points", 2)
            v.reasons.append(f"first coin @{handle} has ever posted (out of character)" if first_ever else
                             f"@{handle} posted its first coin ever only {_ago(age)} ago (still out of character)")
            if pool_age_minutes is not None and pool_age_minutes < self.r.get("fresh_pool_minutes", 60):
                v.score += self.r.get("fresh_pool_points", 1)
                v.reasons.append(f"coin launched {pool_age_minutes:.0f} min ago")
        if v.score >= self.r.get("block_score", 5):
            v.level = "block"
        elif v.score >= self.r.get("caution_score", 2) or episode or state == "caution":
            v.level = "caution"                                   # an episode or a caution: never full size
        if state == "caution":
            v.reasons.append(said)
        return v

    def assess_origin(self, handle: str) -> HackVerdict:
        """A buy that did not come from a post (narrative, wallet, dip): may its source account be trusted now?

        block when the account is compromised or blocked, caution when it is under caution, else ok.
        Marks nothing. An empty handle is ok (the caller records that the origin is unknown).
        """
        v = HackVerdict()
        name = _name(handle)
        if not name:
            return v
        if self.compromised(name):
            v.level, v.reasons = "block", [f"@{name} looks compromised — not buying anything it triggers for now"]
            return v
        state, said = self._active(name)
        if state:
            v.level, v.reasons = state, [said]
        return v
