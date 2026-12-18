"""Shared data shapes for the perps paper desk (BTC, ETH and SOL perpetual futures).

Every module in ctmc.perps speaks these types, so the parts can be built and tested on their own.

Conventions (docs/PERPS_SPEC.md has the full contract):
  * times are epoch seconds, UTC; a bar is keyed by its open time, aligned to its timeframe
  * prices are in the quote currency (USD, USDT and USDC are all treated as USD)
  * sizes are base units (BTC, ETH, SOL); money is USD
  * None always means "unknown" and never stands in for zero. An unknown input must not count
    as a confirming signal anywhere.
  * paper only: nothing in ctmc.perps signs, sends or holds a real order or a key
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Side = Literal["long", "short"]
SIDES: tuple[str, ...] = ("long", "short")
SYMBOLS: tuple[str, ...] = ("BTC", "ETH", "SOL")
TIMEFRAMES: tuple[str, ...] = ("1m", "5m", "10m", "15m", "30m", "1h", "4h", "1d", "1w", "1M")
# Fixed-length timeframes. "1M" is a calendar month (UTC) and "1w" starts Monday 00:00 UTC;
# bars.align() handles both.
TF_SECONDS: dict[str, int] = {"1m": 60, "5m": 300, "10m": 600, "15m": 900, "30m": 1800,
                              "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}

# Why a position (or part of it) was closed. Reports group results by these codes.
EXIT_REASONS: tuple[str, ...] = (
    "stop_initial",     # the first protective stop
    "stop_breakeven",   # the stop after it moved to entry plus costs
    "stop_trail",       # the trailing stop
    "take_profit",      # a profit target filled in full
    "partial",          # a partial profit target (the rest stays open)
    "time",             # time stop or maximum hold
    "trend_flip",       # the tightened stop after the higher-timeframe trend turned
    "liquidation",      # mark price reached the liquidation price
    "manual",           # an owner command
    "risk_off",         # a protection closed it (for example a data outage policy)
)
STOP_REASONS: frozenset[str] = frozenset({"stop_initial", "stop_breakeven", "stop_trail", "trend_flip"})


def sign(side: str) -> int:
    """+1 for a long, -1 for a short."""
    if side == "long":
        return 1
    if side == "short":
        return -1
    raise ValueError(f"unknown side {side!r}")


@dataclass(slots=True)
class Bar:
    """One OHLCV candle. buy_v is taker-buy base volume: None when the source does not give it."""
    t: int                       # open time, epoch seconds UTC, aligned to the timeframe
    o: float
    h: float
    l: float
    c: float
    v: float                     # base volume (>= 0)
    buy_v: float | None = None   # taker-buy base volume, 0 <= buy_v <= v, or None if unknown
    n: int | None = None         # trade count, if known
    closed: bool = True          # False for the bar still forming


@dataclass(slots=True)
class Trade:
    """One public trade. side is the TAKER (aggressor) side: "long" = the taker bought."""
    ts: float
    px: float
    sz: float
    side: str
    source: str


@dataclass(slots=True)
class MarketCtx:
    """A venue's market snapshot for one symbol."""
    symbol: str
    ts: float
    source: str
    mark: float | None = None
    index: float | None = None            # oracle / index price
    mid: float | None = None
    funding_rate: float | None = None     # per funding interval, as a fraction (0.0001 = 0.01%)
    funding_interval_h: float | None = None   # 1 on Hyperliquid, 8 on Binance
    open_interest: float | None = None    # base units
    day_volume_usd: float | None = None

    @property
    def funding_8h(self) -> float | None:
        """Funding normalised to an 8-hour rate, so venues compare."""
        if self.funding_rate is None or not self.funding_interval_h:
            return None
        return self.funding_rate * 8.0 / self.funding_interval_h


@dataclass(slots=True)
class BookSnapshot:
    """Top of an order book. bids best (highest) first, asks best (lowest) first: (price, size)."""
    symbol: str
    ts: float
    source: str
    bids: list[tuple[float, float]] = field(default_factory=list)
    asks: list[tuple[float, float]] = field(default_factory=list)

    @property
    def mid(self) -> float | None:
        if not self.bids or not self.asks:
            return None
        return (self.bids[0][0] + self.asks[0][0]) / 2.0

    @property
    def spread_frac(self) -> float | None:
        """(ask - bid) / mid, or None without both sides."""
        m = self.mid
        if not m:
            return None
        return (self.asks[0][0] - self.bids[0][0]) / m


@dataclass(slots=True)
class Liquidation:
    """A forced close seen on a venue. side is the side of the LIQUIDATED position."""
    symbol: str
    ts: float
    source: str
    side: str        # "long" = a long was liquidated (a forced sell)
    px: float
    sz: float        # base units

    @property
    def usd(self) -> float:
        return self.px * self.sz


@dataclass(slots=True)
class FeedStatus:
    """Health of one source for one kind of data."""
    source: str
    kind: str                  # candles | trades | ctx | book | liquidations | calendar | headlines | polymarket
    ok: bool
    last_ts: float | None = None
    detail: str = ""           # for example "blocked in this region (HTTP 451)"


@dataclass(slots=True)
class TrendState:
    """Direction of one timeframe: +1 up, -1 down, 0 flat or unknown. strength is 0..1."""
    tf: str
    direction: int = 0
    strength: float = 0.0
    note: str = ""             # "insufficient history" when there were too few bars


@dataclass
class Snapshot:
    """Everything the strategy may look at for one symbol at one decision time.

    Keys of the dict fields are fixed by docs/PERPS_SPEC.md (section "Snapshot keys").
    A value of None means unknown; `stale` names every input that was too old to use.
    """
    symbol: str
    ts: float
    price: float | None = None
    trends: dict[str, TrendState] = field(default_factory=dict)
    atr: dict[str, float | None] = field(default_factory=dict)
    vwap: float | None = None
    flow: dict = field(default_factory=dict)
    volume_z: float | None = None
    oi_change_1h: float | None = None
    price_change_1h: float | None = None
    price_change_24h: float | None = None
    funding_8h: float | None = None
    book_imbalance: float | None = None
    spread_frac: float | None = None
    liq: dict = field(default_factory=dict)
    regime: str = "unknown"            # trend | range | chop | unknown
    events: dict = field(default_factory=dict)
    news: dict = field(default_factory=dict)
    polymarket: dict = field(default_factory=dict)
    stale: list[str] = field(default_factory=list)


@dataclass
class Setup:
    """A candidate trade the strategy found. It becomes a position only after the variant's
    filters, the risk plan and the portfolio checks all pass."""
    symbol: str
    side: str
    ts: float
    kind: str                         # breakout | pullback
    trigger_id: str                   # "<symbol>:<side>:<kind>:<trigger bar open time>"; one entry per id
    entry: float                      # reference price at the decision
    stop: float                       # initial protective stop price
    target: float | None              # nearest opposing level used for the room check, None = open sky
    atr: float                        # ATR(14) of the setup timeframe, for buffers and trailing
    score: float                      # 0..100
    components: dict[str, float] = field(default_factory=dict)   # each 0..1
    reasons: list[str] = field(default_factory=list)             # plain-language "why"
    blockers: list[str] = field(default_factory=list)            # hard "why not"; non-empty = never enter
    features: dict = field(default_factory=dict)                 # small numeric digest for the journal

    @property
    def ok(self) -> bool:
        return not self.blockers


@dataclass
class Plan:
    """The sized order for a setup under one variant's risk settings (risk.plan_trade)."""
    symbol: str
    side: str
    leverage: float
    margin: float            # USD isolated margin posted
    notional: float          # margin * leverage, USD at the fill
    qty: float               # base units
    fill: float              # modelled entry fill price (slippage and half spread included)
    stop: float              # protective stop price
    stop_fill: float         # modelled fill if the stop triggers (stop slippage included)
    liq_price: float
    fees_est: float          # entry fee + exit fee at the stop, USD
    planned_loss: float      # USD lost if the stop fills: price loss + fees_est
    r_dist: float            # |fill - stop|, price units


@dataclass
class Position:
    """An open paper position (isolated margin) in one variant's book."""
    id: str
    variant: str
    symbol: str
    side: str
    opened_at: float
    entry: float             # actual modelled fill
    qty: float               # base units still open
    leverage: float
    margin: float            # USD margin for the open qty
    stop: float
    initial_stop: float
    liq_price: float
    r_usd: float             # planned loss at entry (one R in USD) for the full original qty
    r_dist: float            # |entry - initial_stop|
    qty0: float = 0.0            # qty at entry (partial closes shrink qty, never qty0)
    stop_reason: str = "stop_initial"   # the EXIT_REASONS code a stop hit would carry right now
    fees_paid: float = 0.0       # USD, cumulative, this position (entry and partial exits)
    funding_paid: float = 0.0    # USD, cumulative; positive = paid out, negative = received
    realized: float = 0.0        # USD net from partial closes already taken
    high_water: float = 0.0      # best price since entry (long: highest, short: lowest)
    low_water: float = 0.0       # worst price since entry (long: lowest, short: highest)
    breakeven_done: bool = False
    trail_active: bool = False
    partial_done: bool = False
    flipped: bool = False        # the 1h trend turned against it and the stop was tightened
    score: float = 0.0
    kind: str = ""
    trigger_id: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def notional_at_entry(self) -> float:
        return self.qty * self.entry

    def unrealized(self, px: float) -> float:
        """Gross price P&L of the open qty at px (fees and funding not included)."""
        return sign(self.side) * (px - self.entry) * self.qty


@dataclass
class ClosedTrade:
    """A finished position (or a finished partial close) with its full cost accounting."""
    id: str
    variant: str
    symbol: str
    side: str
    opened_at: float
    closed_at: float
    entry: float
    exit: float
    qty: float
    leverage: float
    margin: float
    gross: float             # price P&L of the closed qty
    fees: float              # all fees attributed to the closed qty
    funding: float           # funding attributed to the closed qty (positive = cost)
    net: float               # gross - fees - funding
    r_multiple: float | None  # net / r_usd of the closed share
    reason: str              # one of EXIT_REASONS
    score: float = 0.0
    kind: str = ""
    mfe_r: float | None = None   # best excursion in R before the close
    mae_r: float | None = None   # worst excursion in R before the close
    partial: bool = False        # True when part of the position stays open
    meta: dict = field(default_factory=dict)

    @property
    def hold_s(self) -> float:
        return self.closed_at - self.opened_at


@dataclass
class Decision:
    """One journal line: what a variant did with a setup, or why nothing was eligible."""
    ts: float
    symbol: str
    variant: str
    action: str              # enter | skip
    side: str | None = None
    kind: str | None = None
    score: float | None = None
    reason: str = ""         # the deciding reason in plain language
    reasons: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    features: dict = field(default_factory=dict)
    trigger_id: str = ""


@dataclass
class Action:
    """What the exit manager wants done to a position."""
    kind: str                # move_stop | close
    reason: str              # an EXIT_REASONS code (for move_stop: the code a hit would carry)
    price: float | None = None    # new stop price (move_stop) or reference price (close)
    fraction: float = 1.0         # share of the open qty to close (close only)
