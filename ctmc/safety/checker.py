"""Rug / bundle / honeypot screening, async.  Fail-closed: no data = no trade.

Solana -> rugcheck.xyz report:
  authorities     mint + freeze authority revoked
  Token-2022      no permanent delegate / transfer hook / non-transferable / frozen-by-default,
                  no transfer fee ("tax token")
  liquidity       share of LP locked or burned, read on the deepest pool that holds real money
                  (SOL or a stablecoin) — a 100% lock on a dust pool means nothing
  holders         single-wallet and top-10 concentration (pools, lockers, exchanges excluded
                  using rugcheck's own account labels), total holder count; a report without
                  its holder list or holder count fails (safety.holders_unknown)
  dev             creator's share of supply (unknown = reject), how many tokens the creator has launched
  insiders        top holders flagged as bundled / insider wallets
  + bubble-map funder clustering of top holders (clusters.py)
"""
from __future__ import annotations

from typing import Callable

import math
import httpx

from ctmc.constants import STABLES, WSOL
from ctmc.models import Verdict
from ctmc.safety.clusters import ClusterAnalyzer

RUGCHECK = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"

# rugcheck knownAccounts types that are infrastructure, not people
_NOT_PEOPLE = {"AMM", "LOCKER", "BURN", "EXCHANGE", "CEX", "PROGRAM", "BONDING_CURVE", "POOL", "VAULT"}

# Token-2022 extensions that let someone other than you control your tokens
_DANGEROUS_EXTENSIONS = {
    "permanentdelegate": "permanent delegate (someone can move or burn YOUR tokens)",
    "transferhook": "transfer hook (custom code runs on every transfer — can block sells)",
    "nontransferable": "non-transferable token (you can't sell)",
    "defaultaccountstate": "accounts frozen by default",
    "pausableconfig": "pausable token (an authority can pause every transfer — you can't sell)",
    "scaleduiamountconfig": "scaled balance display (an authority can change the amount your wallet shows)",
}
_ALWAYS_BLOCKED = {"pausableconfig", "scaleduiamountconfig"}     # blocked even when the config list omits them

# What counts as money on the other side of a pool. A junk token "worth" millions is not depth.
_MONEY = STABLES | {WSOL}

# One stable code per check of evaluate_solana, in the order the checks run (Verdict.codes).
SAFETY_CODES = (
    "safety.mint_authority", "safety.freeze_authority", "safety.rugged", "safety.token2022",
    "safety.transfer_fee", "safety.mutable_metadata", "safety.score", "safety.danger",
    "safety.lp_locked", "safety.no_market", "safety.holders_unknown", "safety.holders", "safety.single_holder",
    "safety.top10",
    "safety.dev_unknown", "safety.dev", "safety.creator_tokens", "safety.insiders",
)
REPORT_CACHE_SIZE = 20       # a report on a famous coin is about 2 MB: keep only the newest few


def _num(value) -> float | None:
    """A number, or None when the field is missing or not a number."""
    try:
        return None if value is None or isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _norm(name) -> str:
    return str(name).replace("_", "").replace("-", "").lower()


class ReportCache(dict):
    """mint -> rugcheck report, newest REPORT_CACHE_SIZE only. Evicts on plain `cache[mint] = report`."""

    def __init__(self, size: int = REPORT_CACHE_SIZE):
        super().__init__()
        self.size = size

    def __setitem__(self, mint: str, report: dict) -> None:
        self.pop(mint, None)                         # written again = newest again
        super().__setitem__(mint, report)
        while len(self) > self.size:
            del self[next(iter(self))]               # dicts keep insertion order: the first key is the oldest


def known_pool_owners(rep: dict) -> set[str]:
    """Addresses that belong to pools, lockers, exchanges or programs."""
    owners: set[str] = set()
    for m in rep.get("markets") or []:
        for k in ("pubkey", "liquidityA", "liquidityB", "liquidityAAccount", "liquidityBAccount"):
            v = m.get(k)
            if isinstance(v, dict):                  # live reports: the token account as a dict
                v = v.get("owner")
            if v and isinstance(v, str):
                owners.add(v)
    for addr, info in (rep.get("knownAccounts") or {}).items():
        if str((info or {}).get("type", "")).upper() in _NOT_PEOPLE:
            owners.add(addr)
    for locker in (rep.get("lockers") or {}).values() if isinstance(rep.get("lockers"), dict) else []:
        if isinstance(locker, dict) and locker.get("owner"):
            owners.add(locker["owner"])
    return owners


def people_holders(rep: dict) -> list[dict]:
    pools = known_pool_owners(rep)
    return [h for h in rep.get("topHolders") or []
            if h.get("owner") not in pools and h.get("address") not in pools]


def _extension_names(rep: dict) -> set[str]:
    """Normalised Token-2022 extension names, whatever shape rugcheck returns them in."""
    ext = rep.get("token_extensions") or rep.get("tokenExtensions") or {}
    names: set[str] = set()
    if isinstance(ext, dict):
        for k, v in ext.items():
            if v not in (None, False, {}, []):
                names.add(k.replace("_", "").lower())
    elif isinstance(ext, list):
        for e in ext:
            n = e.get("extension") or e.get("name") if isinstance(e, dict) else e
            if n:
                names.add(str(n).replace("_", "").lower())
    return names


def pool_depth_usd(market: dict, mint: str) -> float | None:
    """Real money in one pool: 2 x the USD value of the side that is NOT the coin.
    None when the pool does not hold the coin, is not paired with SOL or a stablecoin,
    or carries no USD figure."""
    lp = market.get("lp") or {}
    if lp.get("baseMint") == mint:
        other, usd = lp.get("quoteMint"), _num(lp.get("quoteUSD"))
    elif lp.get("quoteMint") == mint:
        other, usd = lp.get("baseMint"), _num(lp.get("baseUSD"))
    else:
        return None
    return 2 * usd if other in _MONEY and usd is not None else None


def lp_lock(rep: dict, mint: str, exempt_types: list[str], min_pool_usd: float) -> tuple[float | None, dict]:
    """Share of LP locked or burned on the DEEPEST real pool (a 100% lock on a dust pool means nothing).

    Returns (percent or None, info). None = no pool to read the lock from.
    info: markets (count), exempt (count of exempt-type markets), pool (pubkey read), depth_usd,
    deepest_usd (deepest real pool seen, even when too shallow), depth_unknown (True when no market
    carries USD depth at all — hand-written reports — and the best lock over the pools is used)."""
    markets = rep.get("markets") or []
    exempt = {_norm(t) for t in exempt_types or []}
    pools = [m for m in markets if _norm(m.get("marketType", "")) not in exempt]
    info = {"markets": len(markets), "exempt": len(markets) - len(pools), "pool": "",
            "depth_usd": None, "deepest_usd": None, "depth_unknown": False}

    def locked(m: dict) -> float:
        return _num((m.get("lp") or {}).get("lpLockedPct")) or 0.0

    if markets and not any(k in (m.get("lp") or {}) for m in markets for k in ("quoteUSD", "baseUSD")):
        info["depth_unknown"] = True
        return (max(map(locked, pools)) if pools else None), info
    depths = [(d, m) for m in pools if (d := pool_depth_usd(m, mint)) is not None]
    if depths:
        depth, deepest = max(depths, key=lambda dm: dm[0])
        info["deepest_usd"] = depth
        if depth >= min_pool_usd:
            info.update(pool=deepest.get("pubkey", ""), depth_usd=depth)
            return locked(deepest), info
    return None, info


def dev_pct(rep: dict) -> float | None:
    """The creator's share of supply in percent. 0.0 without a creator; None when it cannot be told."""
    if not rep.get("creator"):
        return 0.0
    balance, supply = _num(rep.get("creatorBalance")), _num((rep.get("token") or {}).get("supply"))
    if balance is None or not supply:
        return None
    return balance / supply * 100


def insider_pct(rep: dict) -> float:
    """Share of supply held by top holders that rugcheck flags as insiders, in percent."""
    return sum(_num(h.get("pct")) or 0.0 for h in rep.get("topHolders") or [] if h.get("insider"))


class SafetyChecker:
    def __init__(self, rules: dict, cluster_rules: dict | None = None,
                 http: httpx.AsyncClient | None = None, clusters: ClusterAnalyzer | None = None):
        self.r = rules
        self.cr = cluster_rules or {"enabled": False}
        self.http = http or httpx.AsyncClient(timeout=10)
        self.clusters = clusters or (ClusterAnalyzer(self.cr) if self.cr.get("enabled") else None)
        self.last_report: dict[str, dict] = ReportCache()   # mint -> rugcheck report (reused by the rug watch)
        # pacing hooks, set by the runner: on_call(host, n) before every request, on_limit(host) on HTTP 429
        self.on_call: Callable[[str, int], None] | None = None
        self.on_limit: Callable[[str], None] | None = None

    async def report(self, mint: str) -> dict:
        if self.on_call:
            self.on_call("rugcheck", 1)
        r = await self.http.get(RUGCHECK.format(mint=mint))
        if r.status_code == 429 and self.on_limit:
            self.on_limit("rugcheck")
        r.raise_for_status()
        return r.json()

    async def check(self, mint: str, overrides: dict | None = None) -> Verdict:
        """Fetch + evaluate + bubble map, with the base rules (or a profile's overrides)."""
        try:
            rep = await self.report(mint)
        except (httpx.HTTPError, ValueError) as exc:
            return Verdict(False, [f"rugcheck unavailable ({exc.__class__.__name__}) — fail closed"])
        self.last_report[mint] = rep
        v = self.evaluate_solana(rep, overrides)
        if not v:
            return v
        cv = await self.clusters_check(rep)
        return Verdict(cv.ok, (v.reasons if cv.ok else []) + cv.reasons, v.score,
                       codes=v.codes + cv.codes, facts=v.facts)

    async def clusters_check(self, rep: dict) -> Verdict:
        if not self.clusters:
            return Verdict(True, [])
        return await self.clusters.analyze(rep.get("topHolders") or [], rep.get("creator"), known_pool_owners(rep))

    def evaluate_solana(self, rep: dict, overrides: dict | None = None) -> Verdict:
        """Every static check on one rugcheck report. Each failing check adds its reason(s) and ONE
        stable code (SAFETY_CODES, evaluation order); the measured values go into Verdict.facts."""
        r, why, notes, codes = {**self.r, **(overrides or {})}, [], [], []
        token = rep.get("token") or {}

        def fail(code: str, text: str) -> None:
            why.append(text)
            if code not in codes:
                codes.append(code)

        if r.get("strict_reports"):
            if not rep.get("creator") or any(k not in token and k not in rep for k in ("mintAuthority", "freezeAuthority")):
                fail("safety.incomplete", "creator or authority data missing")
            for holder in rep.get("topHolders") or []:
                pct = _num(holder.get("pct"))
                if not holder.get("owner") or pct is None or not 0 <= pct <= 100:
                    fail("safety.incomplete", "invalid holder information")
                    break
            exempt = {_norm(t) for t in r.get("lp_exempt_market_types", [])}
            for market in rep.get("markets") or []:
                if _norm(market.get("marketType", "")) in exempt:
                    continue
                depth = pool_depth_usd(market, rep.get("mint"))
                lock = _num((market.get("lp") or {}).get("lpLockedPct"))
                if depth is None or not math.isfinite(depth) or depth < 0:
                    fail("safety.no_market", "unverified pool depth")
                elif depth >= r.get("lp_min_pool_usd", 5000) and (
                        lock is None or not r.get("min_lp_locked_or_burned_pct", 90) <= lock <= 100):
                    fail("safety.lp_locked", "significant pool missing verified lock")
        # ── authorities ──
        if r.get("require_mint_authority_revoked") and (rep.get("mintAuthority") or token.get("mintAuthority")):
            fail("safety.mint_authority", "mint authority NOT revoked (dev can print supply)")
        if r.get("require_freeze_authority_revoked") and (rep.get("freezeAuthority") or token.get("freezeAuthority")):
            fail("safety.freeze_authority", "freeze authority NOT revoked (dev can freeze your tokens)")
        if rep.get("rugged"):
            fail("safety.rugged", "flagged as rugged")

        # ── Token-2022 traps ──
        blocked = {_norm(e) for e in r.get("block_token2022_extensions", list(_DANGEROUS_EXTENSIONS))} | _ALWAYS_BLOCKED
        for name in sorted(_extension_names(rep) & blocked):
            fail("safety.token2022", _DANGEROUS_EXTENSIONS.get(name, f"Token-2022 extension: {name}"))
        fee = float((rep.get("transferFee") or {}).get("pct") or 0)
        if fee > r.get("max_transfer_fee_pct", 0):
            fail("safety.transfer_fee", f"{fee:g}% transfer fee on every buy/sell (tax token)")

        # ── metadata ──
        meta = rep.get("tokenMeta") or {}
        if meta.get("mutable"):
            if r.get("reject_mutable_metadata"):
                fail("safety.mutable_metadata", "metadata is mutable (name/image can change)")
            else:
                notes.append("metadata is mutable (name/image can change)")

        # ── rugcheck's own risk list ──
        # the raw score is the one on the scale of max_rugcheck_score; score_normalised runs 0-100
        score = rep.get("score")
        if score is None:
            score = rep.get("score_normalised")
        if score is not None and score > r.get("max_rugcheck_score", 1000):
            fail("safety.score", f"rugcheck risk score {score} > {r['max_rugcheck_score']}")
        for risk in rep.get("risks") or []:
            if (risk.get("level") or "").lower() == "danger":
                fail("safety.danger", f"danger: {risk.get('name')}")

        # ── liquidity lock (read on the deepest real pool) ──
        min_pool = r.get("lp_min_pool_usd", 5000)
        lp_pct, lp = lp_lock(rep, rep.get("mint") or "", r.get("lp_exempt_market_types", []), min_pool)
        if lp_pct is not None:
            if lp_pct < r.get("min_lp_locked_or_burned_pct", 90):
                fail("safety.lp_locked", f"only {lp_pct:.0f}% of LP locked/burned")
        elif lp["exempt"]:
            notes.append("still on a bonding curve (no LP that can be pulled)")
        elif lp["markets"]:
            fail("safety.no_market", f"no pool with at least ${min_pool:,.0f} of real liquidity "
                                     f"(deepest ${lp['deepest_usd'] or 0:,.0f})")
        else:
            fail("safety.no_market", "no market / LP data")

        # ── holders (no holder list, or no count while a minimum is set: the checks cannot run - fail closed) ──
        total_holders = int(rep.get("totalHolders") or 0)
        top = rep.get("topHolders")
        if not (isinstance(top, list) and top):
            fail("safety.holders_unknown", "top-holder list missing from the safety report — fail closed")
        if not total_holders and r.get("min_holders", 0) > 0:
            fail("safety.holders_unknown", "holder count missing from the safety report — fail closed")
        if total_holders and total_holders < r.get("min_holders", 0):
            fail("safety.holders", f"only {total_holders} holders")
        people = people_holders(rep)
        pcts = [float(h.get("pct") or 0) for h in people]
        top10 = sum(sorted(pcts, reverse=True)[:10]) if pcts else None
        if pcts:
            if max(pcts) > r.get("max_single_holder_pct", 8):
                fail("safety.single_holder", f"single wallet holds {max(pcts):.1f}%")
            if top10 > r.get("max_top10_holders_pct", 30):
                fail("safety.top10", f"top-10 wallets hold {top10:.1f}%")

        # ── dev ──
        creator = rep.get("creator")
        dev = dev_pct(rep)                           # None = creator known, share not: fail closed
        listed = sum(float(h.get("pct") or 0) for h in rep.get("topHolders") or [] if creator and h.get("owner") == creator)
        if dev is None:
            fail("safety.dev_unknown", "dev wallet balance missing from the safety report — fail closed")
        dev_share = max(dev or 0.0, listed)          # the creator's rows in the holder list count too
        if dev_share > r.get("max_dev_holding_pct", 5):
            fail("safety.dev", f"dev wallet still holds {dev_share:.1f}%")
        launched = rep.get("creatorTokens") or []
        if isinstance(launched, list) and len(launched) > r.get("max_creator_tokens", 10):
            fail("safety.creator_tokens", f"creator has launched {len(launched)} tokens (serial launcher)")

        # ── insiders / bundles ──
        insiders = insider_pct(rep)
        if insiders > r.get("max_insider_cluster_pct", 15):
            fail("safety.insiders", f"bundled/insider wallets control {insiders:.1f}%")
        # insiderNetworks counts flow, not balance (it can exceed the whole supply): a fact, never a gate
        supply = _num(token.get("supply"))
        networks = [_num(n.get("currentHolding")) or 0.0 for n in rep.get("insiderNetworks") or [] if isinstance(n, dict)]

        facts = {"lp_locked_pct": lp_pct, "lp_depth_usd": lp["depth_usd"], "top10_pct": top10,
                 "single_pct": max(pcts) if pcts else None,
                 "dev_pct": dev_share if dev is not None or listed else None,
                 "insider_pct": insiders, "holders": total_holders or None, "score": score,
                 "insider_net_ratio": sum(networks) / supply if supply else None}
        if lp["depth_unknown"]:
            facts["lp_depth_unknown"] = True
        return Verdict(not why, why or notes, score, codes=codes, facts=facts)
