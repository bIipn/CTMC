"""Market data from every Solana DEX, async.

DexScreener   all pools for a token on every DEX (Raydium, Orca, Meteora, Pump AMM, ...)
              -> liquidity, volume and buy/sell counts are SUMMED across pools.
              `marks` reads many coins in one call (price only: one pool per coin).
Jupiter       aggregated price across all routes (1s refresh).
Birdeye       optional (BIRDEYE_API_KEY): holders, unique wallets, websocket prices.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Callable

import httpx

from ctmc.constants import USDC  # re-export for integrations
from ctmc.data.jupiter import Jupiter, number, review
from ctmc.models import PairSnapshot

DEX = "https://api.dexscreener.com"
MARKS_BATCH = 30             # DexScreener tokens/v1 takes up to 30 addresses per call
BIRDEYE = "https://public-api.birdeye.so"


def _ticker(symbol: object) -> str:
    """A symbol the way a tweet writes it: no surrounding spaces, no leading "$", any case. DexScreener
    passes symbols through raw (2026-12-18: dogwifhat is "$WIF", and Fartcoin is "Fartcoin " with a
    trailing space on its main pools but "Fartcoin" on others of the same mint)."""
    return symbol.strip().lstrip("$").strip().upper() if isinstance(symbol, str) else ""


def _f(d: dict | None, k: str) -> float:
    try:
        return float((d or {}).get(k) or 0)
    except (TypeError, ValueError):
        return 0.0


def aggregate_pairs(pairs: list[dict], chain: str = "solana") -> PairSnapshot | None:
    """Fold every pool for one token into a single snapshot."""
    pairs = [p for p in pairs if p.get("chainId") == chain and _f(p, "priceUsd") > 0]
    if not pairs:
        return None
    deepest = max(pairs, key=lambda p: _f(p.get("liquidity"), "usd"))
    pools: dict[str, float] = {}
    for p in pairs:
        pools[p.get("dexId", "?")] = pools.get(p.get("dexId", "?"), 0) + _f(p.get("liquidity"), "usd")

    def total(section: str, key: str) -> float:
        return sum(_f(p.get(section), key) for p in pairs)

    def txns(window: str, side: str) -> int:
        return int(sum(_f((p.get("txns") or {}).get(window), side) for p in pairs))

    created = [int(p["pairCreatedAt"]) for p in pairs if p.get("pairCreatedAt")]
    base = deepest.get("baseToken") or {}
    return PairSnapshot(
        token=base.get("address", ""), symbol=base.get("symbol", "?"),
        pair_address=deepest.get("pairAddress", ""), dex=deepest.get("dexId", ""),
        price_usd=_f(deepest, "priceUsd"),
        liquidity_usd=sum(pools.values()),
        volume_24h=total("volume", "h24"), volume_h1=total("volume", "h1"), volume_m5=total("volume", "m5"),
        change_m5=_f(deepest.get("priceChange"), "m5"), change_h1=_f(deepest.get("priceChange"), "h1"),
        buys_m5=txns("m5", "buys"), sells_m5=txns("m5", "sells"),
        buys_h1=txns("h1", "buys"), sells_h1=txns("h1", "sells"),
        created_at_ms=min(created) if created else 0,
        pools=pools, market_cap=_f(deepest, "marketCap"), fdv=_f(deepest, "fdv"),
        name=base.get("name", ""),
    )


class Market:
    def __init__(self, chain: str = "solana", http: httpx.AsyncClient | None = None):
        self.chain = chain
        self.cap_observer = None
        self.jupiter = Jupiter(self._get)
        self.http = http or httpx.AsyncClient(timeout=8, http2=False)
        self.birdeye_key = os.getenv("BIRDEYE_API_KEY", "")
        # pacing hooks, set by the runner: on_call(host, n) before every request, on_limit(host) on HTTP 429
        self.on_call: Callable[[str, int], None] | None = None
        self.on_limit: Callable[[str], None] | None = None

    async def _get(self, host: str, url: str, **kw) -> httpx.Response:
        """One counted GET to "dexscreener" or "jupiter". The caller still checks the status."""
        if self.on_call:
            self.on_call(host, 1)
        r = await self.http.get(url, **kw)
        if r.status_code == 429 and self.on_limit:
            self.on_limit(host)
        return r

    async def snapshot(self, mint: str) -> PairSnapshot | None:
        r = await self._get("dexscreener", f"{DEX}/token-pairs/v1/{self.chain}/{mint}")
        r.raise_for_status()
        data = r.json()
        rows = data if isinstance(data, list) else data.get("pairs") or []
        if self.cap_observer:
            rows = [p for p in rows if (p.get("baseToken") or {}).get("address") == mint]
        snap = aggregate_pairs(rows, self.chain)
        if snap and self.birdeye_key:
            await self._enrich_birdeye(snap)
        return snap

    async def snapshots(self, mints: list[str]) -> dict[str, PairSnapshot]:
        out = await asyncio.gather(*(self.snapshot(m) for m in mints), return_exceptions=True)
        return {m: s for m, s in zip(mints, out) if isinstance(s, PairSnapshot)}

    async def search_ticker(self, ticker: str, min_liquidity: float) -> PairSnapshot | None:
        """$TICKER -> the single dominant coin with that symbol, or None if ambiguous/small.

        Symbols compare as _ticker() writes them. The search answers at most 30 pairs across every chain,
        so a famous coin can be missing from it altogether (2026-12-18: "WIF" returned no dogwifhat pool,
        only other chains and copycats); then this is None or a copycat that passes the checks below."""
        want = _ticker(ticker)
        r = await self._get("dexscreener", f"{DEX}/latest/dex/search", params={"q": ticker})
        r.raise_for_status()
        by_token: dict[str, list[dict]] = {}
        for p in r.json().get("pairs") or []:
            base = p.get("baseToken") or {}
            if p.get("chainId") == self.chain and want and _ticker(base.get("symbol")) == want and base.get("address"):
                by_token.setdefault(base["address"], []).append(p)
        snaps = sorted((s for s in (aggregate_pairs(v, self.chain) for v in by_token.values()) if s),
                       key=lambda s: s.liquidity_usd, reverse=True)
        if not snaps or snaps[0].liquidity_usd < min_liquidity:
            return None
        # copycat tokens share tickers; demand the leader be at least 10x the runner-up
        if len(snaps) > 1 and snaps[1].liquidity_usd * 10 > snaps[0].liquidity_usd:
            return None
        return snaps[0]

    async def round_trip(self, mint: str, usd: float) -> float:
        """Cost of buying `usd` of a coin and selling it straight back, as a fraction (0.03 = 3%).
        Captures pool fees, price impact and transfer taxes; raises if there is no sell route."""
        return await self.jupiter.round_trip(mint, usd)

    async def entry_snapshot(self, mint):
        """Use exact mint metadata and a block-checked USD mark for new entries only."""
        snap, token, prices = await asyncio.gather(self.snapshot(mint), self.jupiter.token(mint),
                                                    self.jupiter.prices([mint]))
        if snap is None:
            return None
        snap.jupiter_verified = token.get("isVerified") is True
        snap.jupiter_organic = number(token.get("organicScore")) if token.get("organicScore") is not None else None
        snap.jupiter_warning = review(token)
        price = prices.get(mint)
        if not price or not number(snap.price_usd) or abs(snap.price_usd/price-1) > .05:
            snap.jupiter_warning = "missing fresh Jupiter price or DEX divergence over 5%"
        else:
            snap.price_usd = price
        return snap

    async def search_name(self, keyword: str) -> list[PairSnapshot]:
        """Every coin on our chain whose search hit fits `keyword` (one snapshot per token)."""
        r = await self._get("dexscreener", f"{DEX}/latest/dex/search", params={"q": keyword})
        r.raise_for_status()
        by_token: dict[str, list[dict]] = {}
        for p in r.json().get("pairs") or []:
            if p.get("chainId") == self.chain and (p.get("baseToken") or {}).get("address"):
                by_token.setdefault(p["baseToken"]["address"], []).append(p)
        return [s for s in (aggregate_pairs(v, self.chain) for v in by_token.values()) if s]

    async def prices(self, mints: list[str]) -> dict[str, float]:
        return await self.jupiter.prices(mints)

    async def marks(self, mints: list[str]) -> dict[str, tuple[float, str, float]]:
        """Price marks for many coins: mint -> (price USD, pair address, that pool's liquidity USD).
        One DexScreener call per 30 mints. The endpoint picks the pool and it is NOT always the
        main one, so the pair address comes back with the price; coins without a price are left out."""
        want = list(dict.fromkeys(mints))
        out: dict[str, tuple[float, str, float]] = {}
        for i in range(0, len(want), MARKS_BATCH):
            batch = want[i:i + MARKS_BATCH]
            r = await self._get("dexscreener", f"{DEX}/tokens/v1/{self.chain}/{','.join(batch)}")
            r.raise_for_status()
            data = r.json()
            for p in data if isinstance(data, list) else []:
                mint, price, liq = (p.get("baseToken") or {}).get("address"), _f(p, "priceUsd"), _f(p.get("liquidity"), "usd")
                if mint in batch and price > 0 and (mint not in out or liq > out[mint][2]):
                    out[mint] = (price, p.get("pairAddress", ""), liq)
            if self.cap_observer:
                for p in data if isinstance(data, list) else []:
                    mint = (p.get("baseToken") or {}).get("address")
                    if mint in batch and mint in out and p.get("pairAddress") == out[mint][1]:
                        self.cap_observer(mint, _f(p, "marketCap"), out[mint][2])
        return out

    async def _enrich_birdeye(self, s: PairSnapshot) -> None:
        try:
            r = await self.http.get(f"{BIRDEYE}/defi/token_overview", params={"address": s.token},
                                    headers={"X-API-KEY": self.birdeye_key, "x-chain": self.chain})
            d = (r.json() or {}).get("data") or {}
            s.holders = int(d.get("holder") or 0)
            s.unique_wallets_1h = int(d.get("uniqueWallet1h") or 0)
        except (httpx.HTTPError, ValueError):
            pass


class PriceFeed:
    """Continuous prices for open positions + leaders. Calls back on every tick."""

    def __init__(self, market: Market, interval: float = 1.0):
        self.market = market
        self.interval = interval
        self.watch: set[str] = set()
        self.last: dict[str, tuple[float, float]] = {}

    async def run(self, on_price) -> None:
        while True:
            started = time.monotonic()
            if self.watch:
                try:
                    for mint, px in (await self.market.prices(sorted(self.watch))).items():
                        self.last[mint] = (time.time(), px)
                        await on_price(mint, px)
                except (httpx.HTTPError, ValueError):
                    pass
            await asyncio.sleep(max(0.0, self.interval - (time.monotonic() - started)))
