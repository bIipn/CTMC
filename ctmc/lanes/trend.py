"""The trend lane: Jupiter's 1-hour trending list, recorded without trading.

One call every `lanes.trend.poll_seconds` to `tokens/v2/toptrending/1h`. Every coin on the list
is a member of the population (first sighting per `once_per_hours`), except stable coins, wrapped
SOL, the leader coins, the blocklist and anything above `max_mcap_usd`. There are no lane
thresholds: each member is tagged (new | trend | revival by the age of its first pool), its raw
list fields are kept as features, and it is handed to `Trader.consider` like any other lane's
candidate. The lane itself never checks a coin and never buys.

Without JUPITER_API_KEY the lane is inert: it makes no call at all.
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import os
import random
import time
from datetime import datetime

import httpx

from ctmc.config import DEFAULTS
from ctmc.constants import STABLES, WSOL

LANE = "trend"
MAX_SLEEP_S = 1800                 # a failing list backs off, doubling, up to this
GAP_KEY, GAP_KEEP = "gap:trend", 50    # jkv: the last 50 [from, to] stretches without a list

# list field -> feature name (raw values, stored only when present)
_LIST_FIELDS = {
    ("holderCount",): "holder_count", ("organicScore",): "organic_score",
    ("stats1h", "priceChange"): "price_change_1h", ("stats1h", "buyVolume"): "buy_volume_1h",
    ("stats1h", "sellVolume"): "sell_volume_1h", ("stats1h", "numOrganicBuyers"): "organic_buyers_1h",
    ("audit", "topHoldersPercentage"): "top_holders_pct", ("audit", "devBalancePercentage"): "dev_balance_pct",
    ("mcap",): "mcap", ("liquidity",): "liquidity", ("usdPrice",): "price",
}
FEATURE_KEYS = ("holder_count", "organic_score", "price_change_1h", "buy_volume_1h", "sell_volume_1h",
                "organic_buyers_1h", "top_holders_pct", "dev_balance_pct", "launchpad")


def _trend_cfg(cfg: dict) -> dict:
    """The trend section over its defaults; `cfg` is the whole config or the section itself."""
    cfg = cfg or {}
    lanes = cfg.get("lanes")
    own = (lanes.get(LANE) if isinstance(lanes, dict) else None) if "lanes" in cfg else cfg
    c = {**DEFAULTS["lanes"][LANE], **(own if isinstance(own, dict) else {})}
    c["tags"] = {**DEFAULTS["lanes"][LANE]["tags"], **(c.get("tags") if isinstance(c.get("tags"), dict) else {})}
    return c


def _dig(row: dict, path: tuple):
    for key in path:
        if not isinstance(row, dict):
            return None
        row = row.get(key)
    return row


def _number(x) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return float(x) if math.isfinite(x) else None


def _why(exc: Exception) -> str:
    """A failure in a few words, on one line."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return " ".join(f"{exc.__class__.__name__}: {exc}".split())[:160]


def _when(x) -> float | None:
    """An ISO time ("2026-12-09T11:59:17Z") as epoch seconds; None when absent or unreadable."""
    if not isinstance(x, str) or not x:
        return None
    try:
        t = datetime.fromisoformat(x.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.timestamp() if t.tzinfo else None


def parse_rows(payload: list) -> list[dict]:
    """The list rows as flat dicts: mint and symbol, first_pool_at / graduated_at (epoch seconds)
    and the raw list fields. A field that is missing or not a number stays absent; a row without a
    mint is left out. Never raises."""
    out = []
    for raw in payload if isinstance(payload, list) else []:
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"].strip():
            continue
        row = {"mint": raw["id"].strip()}
        if isinstance(raw.get("symbol"), str):
            row["symbol"] = raw["symbol"]
        if isinstance(raw.get("launchpad"), str) and raw["launchpad"]:
            row["launchpad"] = raw["launchpad"]
        for name, path in (("first_pool_at", ("firstPool", "createdAt")), ("graduated_at", ("graduatedAt",))):
            when = _when(_dig(raw, path))
            if when is not None:
                row[name] = when
        for path, name in _LIST_FIELDS.items():
            value = _number(_dig(raw, path))
            if value is not None:
                row[name] = value
        out.append(row)
    return out


def in_population(row: dict, cfg: dict, leaders: set[str]) -> bool:
    """On the list and not excluded: stable coins, wrapped SOL, leader coins, the blocklist and a
    market cap above `max_mcap_usd` are out. (Once per `once_per_hours` is the journal's to say.)"""
    c, mint = _trend_cfg(cfg), row.get("mint")
    if not isinstance(mint, str) or not mint or mint in STABLES or mint == WSOL or mint in (leaders or ()):
        return False
    if mint in set(c.get("blocklist") or ()):
        return False
    mcap, ceiling = row.get("mcap"), _number(c.get("max_mcap_usd"))
    return not (mcap is not None and ceiling is not None and mcap > ceiling)


def tag(row: dict, cfg: dict, now: float) -> str:
    """new (first pool younger than `tags.new_max_hours`), revival (older than
    `tags.revival_min_days`), else trend - also when the first pool's age is unknown."""
    tags = _trend_cfg(cfg)["tags"]
    born = row.get("first_pool_at")
    if born is None:
        return "trend"
    age = now - born
    if age < float(tags["new_max_hours"]) * 3600:
        return "new"
    if age > float(tags["revival_min_days"]) * 86400:
        return "revival"
    return "trend"


def features(row: dict, cfg: dict, now: float) -> dict:
    """What the candidate row keeps: the tag, the raw list inputs, the list price and the minutes
    since graduation (when the list gives a graduation time). Raw trader counts are never kept."""
    out = {"tag": tag(row, cfg, now), **{k: row[k] for k in FEATURE_KEYS if k in row}}
    if "mcap" in row:
        out["list_mcap"] = row["mcap"]
    if "liquidity" in row:
        out["list_liquidity"] = row["liquidity"]
    if "price" in row:
        out["price"] = row["price"]
    if "graduated_at" in row:
        out["min_since_graduation"] = round((now - row["graduated_at"]) / 60, 1)
    return out


class Trend:
    """The poller. `poll_once` is one round; `run` repeats it forever and never raises."""

    def __init__(self, trader, cjournal, http, budget, cfg: dict, rng=None, clock=time.time) -> None:
        self.trader, self.cjournal, self.http, self.budget, self.cfg = trader, cjournal, http, budget, cfg
        self.rng = rng if rng is not None else random.Random()
        self.clock = clock
        self.c = _trend_cfg(cfg)
        self.base_s = max(1.0, float(self.c["poll_seconds"]))
        self.delay = self.base_s                          # seconds until the next poll
        self.backoff_s = float({**DEFAULTS["lanes"], **(cfg.get("lanes") or {})}["backoff_seconds"])
        self.url = os.getenv("JUPITER_API_URL", "https://api.jup.ag") + "/tokens/v2/toptrending/1h"
        self.failing = False                              # inside a run of failed polls

    async def poll_once(self) -> int:
        """One call to the list (keyed and inside the budget only); every new member goes to
        `Trader.consider`. Returns how many were offered. A failed call or an unexpected answer
        offers nothing, backs off and records the gap."""
        key, t = os.environ.get("JUPITER_API_KEY", ""), self.trader
        if not key or self.cjournal is None or t.gate is None or t.halted_now() or t.bank.mode(LANE) == "off":
            return 0
        if not self.budget.can({"jupiter": 1}):
            return 0
        shared = self.cfg.get("market_only") and hasattr(t.market, "jupiter")
        if not shared:
            self.budget.debit("jupiter", 1)
        now = self.clock()
        try:
            if shared:
                payload = await t.market.jupiter.fetch("tokens/v2/toptrending/1h")
            else:
                r = await self.http.get(self.url, headers={"x-api-key": key})
                if r.status_code == 429:
                    self.budget.pause(self.backoff_s)
                r.raise_for_status()
                payload = r.json()
            if not isinstance(payload, list):
                raise ValueError(f"expected a list of coins, got {type(payload).__name__}")
            rows = parse_rows(payload)
            if not rows:
                raise ValueError("no usable coin in the answer")
            members = self._members(rows, now)
        except Exception as exc:
            self.failed(exc)
            return 0
        self._recovered()
        self.rng.shuffle(members)
        for row in members:
            feats = features(row, self.cfg, now)
            await t.consider(row["mint"], LANE, f"on the 1h trending list ({feats['tag']})", signal=LANE,
                             features=feats)
        return len(members)

    async def run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception as exc:                      # never into the runner
                self.failed(exc)
            await asyncio.sleep(self.delay)

    def _members(self, rows: list[dict], now: float) -> list[dict]:
        """New members, each once: in the population and not recorded by this lane lately."""
        leaders = set(getattr(self.trader, "leader_mints", {}) or {})
        leaders.update(self.cfg.get("established", {}).values())
        since = now - float(self.c["once_per_hours"]) * 3600
        out, taken = [], set()
        for row in rows:
            mint = row["mint"]
            if mint in taken or not in_population(row, self.cfg, leaders):
                continue
            taken.add(mint)
            if not self.cjournal.seen(LANE, mint, since):
                out.append(row)
        return out

    def failed(self, exc: Exception) -> None:
        """Back off (doubling, up to 30 min), note the gap, and say so once per run of failures."""
        self.delay = max(self.base_s, min(self.delay * 2, MAX_SLEEP_S))
        self._gap(self.clock(), opening=not self.failing)
        if not self.failing:
            with contextlib.suppress(Exception):
                self.trader.log("KOL", LANE, f"trending list unavailable ({_why(exc)}) — trying again in "
                                             f"{self.delay / 60:g} min, slower while it fails; the gap is noted")
        self.failing = True

    def _recovered(self) -> None:
        self.delay = self.base_s
        if self.failing:
            self._gap(self.clock(), opening=False)
            self.failing = False

    def _gap(self, now: float, opening: bool) -> None:
        """jkv["gap:trend"]: [from, to] per stretch without a list, the last 50. Never raises."""
        try:
            gaps = self.cjournal.get(GAP_KEY, [])
            gaps = [g for g in gaps if isinstance(g, list) and len(g) == 2] if isinstance(gaps, list) else []
            if opening or not gaps:
                gaps.append([now, now])
            else:
                gaps[-1][1] = now
            self.cjournal.put(GAP_KEY, gaps[-GAP_KEEP:])
        except Exception:                                 # a gap note never stops the lane
            pass
