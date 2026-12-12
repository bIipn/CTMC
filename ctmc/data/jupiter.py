"""Read-only Jupiter access. No transaction construction, signing or execution."""
import asyncio
import math
import os
import time
from email.utils import parsedate_to_datetime

from ctmc.constants import USDC, WSOL


def number(v):
    if type(v) not in (int, float) or not math.isfinite(v):
        return 0.
    return float(v)


def review(row):
    audit = row.get("audit")
    if not isinstance(audit, dict):
        return "audit unavailable"
    if "isSus" in audit:
        return "Jupiter suspicious flag"
    if audit.get("mintAuthorityDisabled") is not True or audit.get("freezeAuthorityDisabled") is not True:
        return "mint/freeze revocation not confirmed"
    return ""


def parse_quote(row, src, dst, amount):
    if (not isinstance(row, dict) or row.get("error") or row.get("errorCode")
            or row.get("inputMint") != src or row.get("outputMint") != dst
            or row.get("swapMode") != "ExactIn" or str(row.get("inAmount")) != str(amount)):
        raise ValueError("unavailable or mismatched Jupiter quote")
    raw = str(row.get("outAmount", ""))
    if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) < 2**64:
        raise ValueError("invalid output amount")
    return int(raw)


class Jupiter:
    def __init__(self, get, *, key=None, interval=None):
        self.get = get
        key = os.getenv("JUPITER_API_KEY", "") if key is None else key
        self.headers = {"x-api-key": key} if key else {}
        self.interval = interval if interval is not None else (1.35 if key else 2.15)
        self.lock = asyncio.Lock()
        self.due = 0.
        self.last_block = 0
        self.decimals = {}

    async def fetch(self, path, **params):
        async with self.lock:
            await asyncio.sleep(max(0., self.due - time.monotonic()))
            try:
                r = await self.get("jupiter", "https://api.jup.ag/"+path, params=params, headers=self.headers)
            finally:
                self.due = time.monotonic() + self.interval
            if self.interval and r.status_code == 429:
                self.due = time.monotonic() + 60
            r.raise_for_status()
            date = r.headers.get("date")
            if date and abs(time.time()-parsedate_to_datetime(date).timestamp()) > 45:
                raise ValueError("stale Jupiter HTTP timestamp")
            return r.json()

    async def quote(self, src, dst, amount):
        if type(amount) is not int or not 0 < amount < 2**64 or src == dst:
            raise ValueError("invalid quote request")
        row = await self.fetch("swap/v2/order", inputMint=src, outputMint=dst, amount=amount)
        return parse_quote(row, src, dst, amount)

    async def round_trip(self, mint, usd):
        raw = int(usd * 1e6)
        qty = await self.quote(USDC, mint, raw)
        back = await self.quote(mint, USDC, qty)
        return max(0., 1-back/raw)

    async def token(self, mint):
        rows = await self.fetch("tokens/v2/search", query=mint)
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("id") == mint:
                return row
        raise ValueError("Jupiter did not return the exact mint")

    async def prices(self, mints):
        result = {}
        unique = list(dict.fromkeys(mints))
        for i in range(0, len(unique), 49):
            chunk = unique[i:i+49]
            rows = await self.fetch("price/v3", ids=",".join(dict.fromkeys([WSOL]+chunk)))
            if not isinstance(rows, dict):
                raise ValueError("invalid price response")
            anchor = number((rows.get(WSOL) or {}).get("blockId"))
            if anchor <= 0 or anchor < self.last_block - 10:
                raise ValueError("missing or regressing SOL reference block")
            self.last_block = max(self.last_block, anchor)
            for mint in chunk:
                item = rows.get(mint) or {}
                decimals = item.get("decimals")
                if type(decimals) is int and 0 <= decimals <= 18:
                    self.decimals[mint] = decimals
                px, block = number(item.get("usdPrice")), number(item.get("blockId"))
                if px > 0 and block > 0 and abs(anchor-block) <= 150:
                    result[mint] = px
        return result
