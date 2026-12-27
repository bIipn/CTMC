"""flow_book.py: the paper account of the "follow the buyers" book. It holds about twenty trades at once against
one shared balance (cross margin, as on Hyperliquid), so no trade has a stop or a liquidation price of its own:
the account as a whole pays for all of them.

Every change is one write to the store, made before the account itself changes, so a restart finds exactly what
was held. Paper money only: nothing here reaches a venue.
"""
from __future__ import annotations

import dataclasses
import math
from collections.abc import Mapping

from ctmc.perps.flow import BOOK, DAY_S, Held
from ctmc.perps.models import ClosedTrade, Position, sign
from ctmc.perps.paper import topup
from ctmc.perps.store import PerpsStore

ALL = 1 - 1e-9                # a cut of this share of a trade or more closes it


def flow_refills(store: PerpsStore) -> list[tuple[float, float]]:
    """(time, dollars) of the paper money added to the account so far, oldest first: never a profit."""
    return [(ts, usd) for ts, usd in store.get("flow_refills") or []]


class FlowBook:
    def __init__(self, store: PerpsStore, cfg: Mapping, fee_rate: float) -> None:
        self.store, self.cfg, self.fee_rate = store, cfg, fee_rate
        self.positions: dict[str, Position] = {pos.symbol: pos for pos in store.positions(BOOK)}
        trades = store.trades(BOOK)
        self._closed = [(trade.closed_at, trade.net) for trade in trades]
        self._took = {trade.symbol: trade.closed_at for trade in trades if trade.reason == "take_profit"}
        self.refills = flow_refills(store)

    # --- what it is worth ---------------------------------------------------------------------------

    @property
    def realized(self) -> float:
        return math.fsum(net for _, net in self._closed)

    def equity(self, marks: Mapping[str, float]) -> float | None:
        """The account with every open trade at its mark, fees and funding paid so far taken off; None while a
        held coin has no mark."""
        terms = [self.cfg["starting_equity"], *(usd for _, usd in self.refills), *(net for _, net in self._closed)]
        for coin, pos in self.positions.items():
            if coin not in marks:
                return None
            terms += [pos.unrealized(marks[coin]), -pos.fees_paid, -pos.funding_paid]
        return math.fsum(terms)

    def held(self, marks: Mapping[str, float]) -> dict[str, Held]:
        return {coin: Held(pos.side, pos.qty * marks[coin], pos.meta["share"], marks[coin] / pos.entry - 1)
                for coin, pos in self.positions.items() if coin in marks}

    def resting(self, day: int) -> set[str]:
        """The coins to leave alone in the trades on the ranking of `day`, which are made the day after it: a short's
        profit was taken there less than short_rest_days before."""
        return {coin for coin, at in self._took.items() if day + 1 - at // DAY_S < self.cfg["short_rest_days"]}

    def room(self, marks: Mapping[str, float]) -> float | None:
        """The dollars not tied up: equity less the least margin the venue asks for what is held."""
        equity = self.equity(marks)
        return None if equity is None else equity - self._margin(marks)

    def lost(self, marks: Mapping[str, float]) -> bool:
        """True once the account no longer covers half the least margin of what it holds: Hyperliquid then
        closes everything."""
        equity = self.equity(marks)
        return equity is not None and bool(self.positions) and equity <= self._margin(marks) / 2

    def _margin(self, marks: Mapping[str, float]) -> float:
        return math.fsum(pos.qty * marks[coin] / pos.meta["max_leverage"] for coin, pos in self.positions.items())

    # --- what it does -------------------------------------------------------------------------------

    def open(self, coin: str, side: str, usd: float, px: float, now: float, *, share: float, max_leverage: float,
             score: float, day: int) -> Position:
        """A new trade of `usd` dollars at px. It puts min_trade_usd down and borrows the rest, or puts more down
        where the coin allows less leverage than that."""
        if coin in self.positions:
            raise ValueError(f"{coin} is already held")
        _usable(usd=usd, px=px, share=share, max_leverage=max_leverage)
        leverage = min(max_leverage, max(1.0, usd / self.cfg["min_trade_usd"]))
        fee = usd * self.fee_rate
        pos = Position(
            id=f"{BOOK}-{coin}-{int(now * 1000)}", variant=BOOK, symbol=coin, side=side, opened_at=now, entry=px,
            qty=usd / px, leverage=leverage, margin=usd / leverage, stop=None, initial_stop=None, liq_price=None,
            r_usd=None, r_dist=None, stop_reason="", fees_paid=fee, kind=BOOK, funding_ts=now, score=score,
            meta={"share": share, "max_leverage": max_leverage, "day": day, "pieces": 0})
        self.store.open_position(pos, self._fill(pos, now, "entry", px, pos.qty, fee, BOOK))
        self.positions[coin] = pos
        return pos

    def close(self, coin: str, px: float, now: float, reason: str) -> ClosedTrade:
        return self._take(coin, 1.0, px, now, reason)

    def cut(self, coin: str, usd: float, px: float, now: float, reason: str) -> ClosedTrade:
        """Close `usd` dollars of a trade and leave the rest running."""
        _usable(usd=usd, px=px)
        return self._take(coin, usd / px / self.positions[coin].qty, px, now, reason)

    def _take(self, coin: str, part: float, px: float, now: float, reason: str) -> ClosedTrade:
        _usable(px=px)
        pos = self.positions[coin]
        part = 1.0 if part >= ALL else part
        qty, piece = pos.qty * part, pos.meta["pieces"] + 1
        gross = sign(pos.side) * (px - pos.entry) * qty
        fee = qty * px * self.fee_rate
        fees, funding = pos.fees_paid * part + fee, pos.funding_paid * part
        trade = ClosedTrade(
            id=pos.id, variant=BOOK, symbol=coin, side=pos.side, opened_at=pos.opened_at, closed_at=now,
            entry=pos.entry, exit=px, qty=qty, leverage=pos.leverage, margin=pos.margin * part, gross=gross,
            fees=fees, funding=funding, net=gross - fees - funding, r_multiple=None, reason=reason, score=pos.score,
            kind=BOOK, partial=part < 1.0, piece=piece, meta={"day": pos.meta["day"], "share": pos.meta["share"]})
        rest = None
        if part < 1.0:
            left = 1.0 - part
            rest = dataclasses.replace(
                pos, qty=pos.qty * left, margin=pos.margin * left, fees_paid=pos.fees_paid * left,
                funding_paid=pos.funding_paid * left, realized=pos.realized + trade.net,
                meta={**pos.meta, "pieces": piece})
        self.store.close_position(trade, self._fill(pos, now, "exit" if rest is None else "partial", px, qty, fee,
                                                    reason, piece), rest)
        self._closed.append((now, trade.net))
        if reason == "take_profit":
            self._took[coin] = now
        if rest is None:
            del self.positions[coin]
        else:
            self.positions[coin] = rest
        return trade

    def refill(self, marks: Mapping[str, float], now: float) -> bool:
        """New paper money once the account is worth less than refill_below_usd, its open trades counted: its
        closed trades alone hold the losers, while the winners run on for weeks."""
        equity = self.equity(marks)
        added = 0.0 if equity is None else topup(equity, self.cfg["refill_below_usd"], self.cfg["refill_usd"])
        if not added:
            return False
        self.store.put("flow_refills", [*self.refills, (now, added)])
        self.refills.append((now, added))
        return True

    def fund(self, coin: str, ts: float, rate: float, px: float) -> float:
        """One hour's funding: a long pays a positive rate and a short receives it. An hour already paid, or from
        before the trade, changes nothing. Returns the dollars paid (negative: received)."""
        _usable(px=px)
        if not math.isfinite(rate):
            raise ValueError(f"not a funding rate: {rate!r}")
        pos = self.positions[coin]
        if ts <= pos.funding_ts:
            return 0.0
        paid = sign(pos.side) * pos.qty * px * rate
        after = dataclasses.replace(pos, funding_paid=pos.funding_paid + paid, funding_ts=ts)
        self.store.record_funding(ts, BOOK, pos.id, coin, rate, paid, after)
        self.positions[coin] = after
        return paid

    @staticmethod
    def _fill(pos: Position, now: float, kind: str, px: float, qty: float, fee: float, reason: str,
              piece: int = 0) -> dict:
        return {"id": f"{pos.id}:{piece}", "ts": now, "variant": BOOK, "symbol": pos.symbol, "side": pos.side,
                "kind": kind, "px": px, "qty": qty, "fee": fee, "reason": reason}


def _usable(**numbers: float) -> None:
    for name, value in numbers.items():
        if not (isinstance(value, (int, float)) and math.isfinite(value) and value > 0):
            raise ValueError(f"{name} must be a positive number, got {value!r}")
