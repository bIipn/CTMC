"""Outcome tracker: what happened to each candidate after the bot looked at it.

Every first sighting and every buy in the candidate journal is followed for `journal.follow_days`
with price marks from DexScreener (up to 30 coins per call): often at first, rarely later
(`journal.tiers`). Prices are kept as multiples of the reference price - the price at the look
plus half the buy-then-sell cost, so an entry is never flattered by a free fill.

  horizons    the multiple at the first mark at or after 1 h, 6 h, 24 h, 7 d and 30 d
  extremes    highest and lowest multiple, and when 2x and one half were first touched
  dead        `dead_checks` marks in a row with no pool, or a price `dead_drop_pct` below the
              reference. A dead coin is looked at once a day; a horizon it reaches after that
              holds the last multiple, or 0.0 when the pool is gone - never a win
  gappy       a mark arrived more than three times its interval late (the tracker was starved
              or the bot was off): the row is incomplete and stays out of every average
  suspect     the mark came from another pool than the first one, from a pool thinner than
              `min_liquidity_usd`, or (checked coins) the first mark was more than 10% away
              from the price seen at the check
  path        for would-buy rows only: a point per move of `path_min_move_pct`, at most
              `path_max_points`. When the row ends, the configured exits are replayed over it
              with the unchanged time machine (ctmc/simulate.py) and the banked multiple is
              stored - sample prices, not fills, so the figure is optimistic

The tracker only reads prices. It asks the call budget before every call and goes without when
the budget is short; a failed call changes nothing and is tried again on the next pass.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from pathlib import Path

from ctmc.candidates import WOULD_BUY, prune_file, rules_version
from ctmc.config import DEFAULTS
from ctmc.simulate import replay

BATCH = 30                        # coins per price call (the most DexScreener takes in one request)
STEP_S = 5.0                      # the tracker wakes this often
MARK_COST = {"dexscreener": 1}    # what one price call costs the shared budget
HORIZONS = (("m_1h", 3600.0), ("m_6h", 6 * 3600.0), ("m_24h", 86400.0), ("m_7d", 7 * 86400.0), ("m_30d", 30 * 86400.0))
DEAD_INTERVAL_S = 86400.0         # a dead coin is looked at once a day
LATE_FACTOR = 3.0                 # a mark later than this many intervals makes the row gappy
FIRST_MARK_TOLERANCE = 0.10       # first mark further than this from the checked price = another pool


def tier_interval(age_min: float, tiers: list[list[float]]) -> float:
    """Seconds between price marks for a candidate this many minutes old.

    `tiers` is [[age in minutes up to, seconds], ...]; past the last tier its interval stays.
    """
    tiers = sorted(tiers or DEFAULTS["journal"]["tiers"])
    for up_to, seconds in tiers:
        if age_min < up_to:
            return float(seconds)
    return float(tiers[-1][1])


class OutcomeTracker:
    """Follows the due candidates of a journal. `marks` is an async function
    (mints) -> {mint: (price USD, pair address, pool liquidity USD)}; `cfg` is the whole config."""

    def __init__(self, cjournal, marks, cfg: dict, budget=None, clock=time.time) -> None:
        self.cj, self.marks, self.cfg, self.budget, self.clock = cjournal, marks, cfg or {}, budget, clock
        own = self.cfg.get("journal") or {}
        self.j = {**DEFAULTS["journal"], **{k: v for k, v in own.items() if v is not None}}
        self.last_error = ""                              # the latest failed price call, for whoever wants to show it
        self._calls: deque[float] = deque()               # when the price calls of the last minute were made
        self._pruned_day: int | None = None

    # ── one mark on one candidate (pure) ─────────────────────
    def apply(self, row, mark: tuple[float, str, float] | None, now: float) -> tuple[dict, tuple | None]:
        """What one price mark (None = the coin had no priced pool) changes on one due row.

        Returns (outcome fields to write, path point (candidate id, seconds, multiple) or None).
        Reads nothing but its arguments and the journal settings.
        """
        j, ts, ref = self.j, row["ts"], row["ref_price"]
        age = max(0.0, now - ts)
        was = row["status"]
        last = row["last_ts"]
        due = row["next_due"] if row["next_due"] is not None else now
        interval = due - last if last is not None else tier_interval(0, j["tiers"])
        out = {"last_ts": now,
               "gappy": int(bool(row["gappy"]) or now - due > LATE_FACTOR * interval),
               "max_gap_s": max(row["max_gap_s"] or 0.0, now - (last if last is not None else ts))}

        mult = None
        if mark is not None and mark[0] and mark[0] > 0:
            price, pair, liq = mark
            mult = price / ref
            suspect = bool(row["suspect"])
            if not row["n_samples"]:                      # the first mark pins the pool
                out["pair"] = pair
                seen_at = row["price"]
                suspect |= bool(row["vetted"] and seen_at and abs(price / seen_at - 1) > FIRST_MARK_TOLERANCE)
            else:
                suspect |= pair != row["pair"]
            suspect |= (liq or 0.0) < float(j["min_liquidity_usd"])
            out.update(last_price=price, n_samples=(row["n_samples"] or 0) + 1, suspect=int(suspect))
            if mult > row["max_mult"]:
                out.update(max_mult=mult, max_ts=now)
            if mult < row["min_mult"]:
                out.update(min_mult=mult, min_ts=now)
            if row["t_2x"] is None and mult >= 2:
                out["t_2x"] = age
            if row["t_half"] is None and mult <= 0.5:
                out["t_half"] = age

        # death: several marks in a row with no pool, or with the price all but gone
        gone = mult is None or mult * 100 <= 100 - float(j["dead_drop_pct"])
        out["misses"] = (row["misses"] or 0) + 1 if gone else 0
        status = was
        if was == "open" and out["misses"] >= int(j["dead_checks"]):
            status, out["t_dead"] = "dead", age
        # what this moment is worth: the mark, or nothing at all once a dead coin's pool is gone
        worth = mult if mult is not None else (0.0 if status == "dead" else None)
        if worth is not None:
            for name, seconds in HORIZONS:
                if row[name] is None and age >= seconds:
                    out[name] = worth
            if age >= float(j["follow_days"]) * 86400:
                status = "done"
        out["status"] = status
        out["next_due"] = None if status == "done" else now + (
            DEAD_INTERVAL_S if status == "dead" else tier_interval(age / 60, j["tiers"]))

        point = None
        if was == "open" and row["decision"] in WOULD_BUY and worth is not None:
            ended = status != "open"                      # the last slot is kept for the point a path ends on
            room = row["n_path"] < int(j["path_max_points"]) - (0 if ended else 1)
            before = row["path_mult"]
            moved = before is None or (abs(worth / before - 1) * 100 >= float(j["path_min_move_pct"])
                                       if before > 0 else worth > 0)
            if room and moved:
                point = (row["cand_id"], int(age), worth)
        return out, point

    # ── one pass ─────────────────────────────────────────────
    def _can(self) -> bool:
        return self.budget is None or self.budget.can(MARK_COST)

    async def step(self) -> int:
        """Mark the candidates that are due, youngest first. Returns how many rows were updated.

        At most `journal.max_calls_per_min` calls a minute, each for up to 30 coins and each
        written in one transaction. Nothing is called when the budget is short.
        """
        now = self.clock()
        while self._calls and now - self._calls[0] >= 60:
            self._calls.popleft()
        room = int(self.j["max_calls_per_min"]) - len(self._calls)
        if room <= 0 or not self._can():
            return 0
        by_mint: dict[str, list] = {}
        for row in self.cj.due(now, room * BATCH):
            by_mint.setdefault(row["mint"], []).append(row)
        mints, updated = list(by_mint), 0
        for i in range(0, len(mints), BATCH):
            if i and not self._can():                     # asked before every call
                break
            batch = mints[i:i + BATCH]
            self._calls.append(self.clock())
            try:
                marks = await self.marks(batch)
            except Exception as exc:                      # nothing changes; the next pass tries again
                self.last_error = f"{exc.__class__.__name__}: {exc}"
                break
            now = self.clock()
            updates, points = [], []
            for mint in batch:
                for row in by_mint[mint]:
                    fields, point = self.apply(row, marks.get(mint), now)
                    if point:
                        points.append(point)
                    if fields["status"] != "open" and row["sim_base"] is None and row["decision"] in WOULD_BUY:
                        fields.update(self._replay(row, point))
                    updates.append((row["cand_id"], fields))
            self.cj.save_marks(updates, points)
            updated += len(updates)
        return updated

    def _replay(self, row, point: tuple | None) -> dict:
        """The configured exits run over a finished would-buy row's stored path."""
        path = self.cj.path(row["cand_id"])
        if point:                                         # not written yet: it goes out with this batch
            path = [p for p in path if p[0] < point[1]] + [(float(point[1]), point[2])]
        if not path:
            return {}
        # the reference price holds the buy half of the round trip; every simulated sale pays the other half
        trip = row["trip_pct"] if row["trip_pct"] is not None else (self.cfg.get("checks") or {}).get(
            "assumed_round_trip_pct", 3)
        return {"sim_base": replay(path, self.cfg.get("exits") or {}, float(trip) / 100 / 2),
                "sim_rules": rules_version(self.cfg, row["lane"])}

    async def _housekeeping(self, now: float) -> int:
        """The journal's daily prune, off the event loop: in a thread, on a connection of its
        own, so a post that arrives meanwhile is not kept waiting. An in-memory journal has no
        second connection and is pruned in place."""
        if isinstance(getattr(self.cj, "file", None), Path):
            return await asyncio.to_thread(prune_file, self.cj.file, self.cj.cfg, now)
        return self.cj.prune(now)

    async def run(self) -> None:
        """Follow candidates for good: a pass every few seconds, housekeeping once a day."""
        while True:
            await self.step()
            day = int(self.clock() // 86400)
            if day != self._pruned_day:
                await self._housekeeping(self.clock())
                self._pruned_day = day
            await asyncio.sleep(STEP_S)
