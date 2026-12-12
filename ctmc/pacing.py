"""Pacing: who may call the outside world, and when.

Two small objects, both plain synchronous arithmetic (nothing here can be awaited, so nothing
on the buy path can ever wait on them):

Budget      counts every request per host over the last 60 seconds. The primary path is only
            counted, never refused. Discovery code asks `can(...)` first and goes without when
            the budget is short or a "too many requests" answer paused it.
ShadowGate  the one queue every shadow check passes through. Lanes only hand candidates in;
            one worker takes at most one out per spacing window, never while a real buy is
            running and never right after a watched account posted.
"""
from __future__ import annotations

import time
from collections import OrderedDict, deque

from ctmc.config import DEFAULTS

VET_COST = {"jupiter": 2, "rugcheck": 1, "dexscreener": 1}   # the requests one full check of a coin makes
WINDOW_S = 60.0


def limits(cfg: dict, keyed: bool) -> dict[str, int]:
    """Calls per minute discovery may see used, per host, from `lanes.budget`.

    Without a Jupiter key the smaller keyless allowance applies; the price feed alone fills it,
    so discovery then makes no Jupiter call at all.
    """
    b = {**DEFAULTS["lanes"]["budget"], **((cfg.get("lanes") or {}).get("budget") or {})}
    return {"jupiter": b["jupiter_keyed" if keyed else "jupiter_keyless"],
            "dexscreener": b["dexscreener"], "rugcheck": b["rugcheck"]}


class Budget:
    """Sliding 60-second call counter per host."""

    def __init__(self, limits: dict[str, int], clock=time.monotonic) -> None:
        self.limits = dict(limits)
        self.clock = clock
        self._calls: dict[str, deque[tuple[float, int]]] = {}
        self._used: dict[str, int] = {}
        self._paused_until: float | None = None

    def _forget(self, name: str, now: float) -> None:
        calls = self._calls.get(name)
        while calls and now - calls[0][0] >= WINDOW_S:
            self._used[name] -= calls.popleft()[1]

    def debit(self, name: str, n: int = 1) -> None:
        """Count n calls to a host. Never refuses and never waits: the primary path calls this too."""
        now = self.clock()
        self._forget(name, now)
        self._calls.setdefault(name, deque()).append((now, n))
        self._used[name] = self._used.get(name, 0) + n

    def used(self, name: str) -> int:
        """Calls to this host in the last 60 seconds."""
        self._forget(name, self.clock())
        return self._used.get(name, 0)

    def can(self, need: dict[str, int]) -> bool:
        """Discovery only: is there room for these calls on every host? A host without a limit has none."""
        if self.paused():
            return False
        return all(self.used(name) + n <= self.limits.get(name, 0) for name, n in need.items())

    def pause(self, seconds: float) -> None:
        """Stop all discovery work for this long (a host answered "too many requests")."""
        until = self.clock() + seconds
        self._paused_until = until if self._paused_until is None else max(self._paused_until, until)

    def paused(self) -> bool:
        return self._paused_until is not None and self.clock() < self._paused_until


class ShadowGate:
    """The only door to a shadow check: a bounded queue with a cooldown per (lane, coin).

    `offer` is O(1) and touches neither network nor database. An item is a plain dict; `take`
    returns the very same object with `features["wait_s"]` (seconds it spent queued) filled in.
    `stale` hands back what will never be checked, each as a copy with a `code` key added.
    """

    def __init__(self, budget: Budget, cfg: dict, keyed: bool, clock=time.monotonic) -> None:
        lanes = {**DEFAULTS["lanes"], **(cfg.get("lanes") or {})}
        journal = {**DEFAULTS["journal"], **(cfg.get("journal") or {})}
        self.budget, self.keyed, self.clock = budget, keyed, clock
        self.vet_cost = dict(VET_COST, jupiter=4) if cfg.get("checks",{}).get("strict_orders") else VET_COST
        self.spacing_s = float(lanes["shadow_vet_spacing_s"])
        self.quiet_s = float(lanes["shadow_quiet_after_tweet_s"])
        self.max_wait_s = float(lanes["shadow_max_wait_s"])
        self.size = max(1, int(lanes["shadow_queue"]))
        self.cooldown_s = float(journal["dedupe_minutes"]) * 60
        self._queue: deque[tuple[dict, float, bool]] = deque()    # (item, first offered at, came back once)
        self._offered: OrderedDict[tuple[str, str], float] = OrderedDict()   # (lane, mint) -> when, oldest first
        self._dropped: list[dict] = []                            # waiting to be handed back by stale()
        self._out: tuple[dict, float, bool] | None = None         # what take() handed out last
        self._last_take: float | None = None
        self._last_tweet: float | None = None

    @property
    def pending(self) -> int:
        return len(self._queue)

    def offer(self, lane: str, mint: str, item: dict) -> str:
        """Hand a candidate in. "" = queued; else budget.cooldown (seen a moment ago, costs
        nothing) or budget.no_key (no Jupiter key: record it once, it is never checked)."""
        now = self.clock()
        while self._offered and now - next(iter(self._offered.values())) >= self.cooldown_s:
            self._offered.popitem(last=False)
        if (lane, mint) in self._offered:
            return "budget.cooldown"
        self._offered[(lane, mint)] = now
        if not self.keyed:
            return "budget.no_key"
        while len(self._queue) >= self.size:                      # full: the oldest gives way
            old, since, _ = self._queue.popleft()
            self._drop(old, since, "budget.queue_full", now)
        self._queue.append((item, now, False))
        return ""

    def take(self, buying: bool) -> dict | None:
        """The next candidate to check, or None when now is not the time: a real buy is running,
        the last check was under `shadow_vet_spacing_s` ago, a watched account posted under
        `shadow_quiet_after_tweet_s` ago, discovery is paused or the call budget is short."""
        now = self.clock()
        self._expire(now)
        if not self._queue or buying or not self.keyed:
            return None
        if self._last_take is not None and now - self._last_take < self.spacing_s:
            return None
        if self._last_tweet is not None and now - self._last_tweet < self.quiet_s:
            return None
        if not self.budget.can(self.vet_cost):                         # also false while paused
            return None
        self._out, self._last_take = self._queue.popleft(), now
        item, since, _ = self._out
        item["features"] = _waited(item, now - since)
        return item

    def stale(self) -> list[dict]:
        """Candidates that will not be checked: they waited longer than `shadow_max_wait_s`
        (code budget.stale) or were pushed out of a full queue (budget.queue_full).
        Each is handed back once."""
        self._expire(self.clock())
        out, self._dropped = self._dropped, []
        return out

    def requeue(self, item: dict) -> None:
        """Put the item `take` handed out last back at the front (its check was interrupted).

        Works once per item: interrupted a second time it is given up as budget.stale.
        Anything that is not that very object is ignored.
        """
        if self._out is None or self._out[0] is not item:
            return
        (item, since, came_back), self._out = self._out, None
        if came_back:
            self._drop(item, since, "budget.stale", self.clock())
        else:
            self._queue.appendleft((item, since, True))

    def note_tweet(self) -> None:
        """A watched account just posted: shadow checks keep quiet for a while."""
        self._last_tweet = self.clock()

    def _expire(self, now: float) -> None:
        while self._queue and now - self._queue[0][1] > self.max_wait_s:    # the oldest is always in front
            item, since, _ = self._queue.popleft()
            self._drop(item, since, "budget.stale", now)

    def _drop(self, item: dict, since: float, code: str, now: float) -> None:
        self._dropped.append({**item, "features": _waited(item, now - since), "code": code})


def _waited(item: dict, seconds: float) -> dict:
    return {**(item.get("features") or {}), "wait_s": round(seconds, 1)}
