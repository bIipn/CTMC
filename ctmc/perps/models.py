"""Shared data shapes for the perps paper desk (majors and liquid meme perpetual futures).

Every module in ctmc.perps speaks these types, so the parts can be built and tested on their own.

Conventions (docs/PERPS_SPEC.md has the full contract):
  * times are epoch seconds, UTC; a bar is keyed by its open time, aligned to its timeframe
  * prices are in the quote currency (USD, USDT and USDC are all treated as USD)
  * sizes are in the desk's canonical unit (Hyperliquid's name: kPEPE is 1000 PEPE); money is USD
  * None always means "unknown" and never stands in for zero. An unknown input must not count
    as a confirming signal anywhere.
  * paper only: nothing in ctmc.perps signs, sends or holds a real order or a key
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Side = Literal["long", "short"]
SIDES: tuple[str, ...] = ("long", "short")
# Canonical names match Hyperliquid, the bar venue when Binance refuses the region.
# kPEPE is Hyperliquid's 1000-PEPE contract. Thin or freshly listed memes stay off this list:
# the paper desk needs a venue ceiling, a liquidation feed and enough history to seed the trends.
SYMBOLS: tuple[str, ...] = ("BTC", "ETH", "SOL", "DOGE", "kPEPE", "WIF", "FARTCOIN", "TRUMP",
                            "HYPE", "ZEC", "XRP", "NEAR", "PUMP", "ENA", "ONDO", "WLD")
MAJORS: tuple[str, ...] = ("BTC", "ETH", "SOL")

# Venue spellings. A missing key means that venue does not list the contract.
BINANCE_SYMBOL: dict[str, str] = {
    "BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT", "DOGE": "DOGEUSDT",
    "kPEPE": "1000PEPEUSDT", "WIF": "WIFUSDT", "FARTCOIN": "FARTCOINUSDT", "TRUMP": "TRUMPUSDT",
    "HYPE": "HYPEUSDT", "ZEC": "ZECUSDT", "XRP": "XRPUSDT", "NEAR": "NEARUSDT", "PUMP": "PUMPUSDT",
    "ENA": "ENAUSDT", "ONDO": "ONDOUSDT", "WLD": "WLDUSDT",
}
BYBIT_SYMBOL: dict[str, str] = {**BINANCE_SYMBOL, "PUMP": "PUMPFUNUSDT"}
OKX_SYMBOL: dict[str, str] = {
    "BTC": "BTC-USDT-SWAP", "ETH": "ETH-USDT-SWAP", "SOL": "SOL-USDT-SWAP", "DOGE": "DOGE-USDT-SWAP",
    "kPEPE": "PEPE-USDT-SWAP", "WIF": "WIF-USDT-SWAP", "FARTCOIN": "FARTCOIN-USDT-SWAP",
    "TRUMP": "TRUMP-USDT-SWAP", "HYPE": "HYPE-USDT-SWAP", "ZEC": "ZEC-USDT-SWAP", "XRP": "XRP-USDT-SWAP",
    "NEAR": "NEAR-USDT-SWAP", "PUMP": "PUMP-USDT-SWAP", "ENA": "ENA-USDT-SWAP", "ONDO": "ONDO-USDT-SWAP",
    "WLD": "WLD-USDT-SWAP",
}
# Coins of the canonical unit per OKX contract. Checked against OKX ctVal in December 2026:
# DOGE 1000, PEPE 10_000_000 PEPE (= 10_000 kPEPE), WIF 1, FARTCOIN 1, TRUMP 0.1,
# HYPE 0.1, ZEC 0.01, XRP 100, NEAR 10, PUMP 1000, ENA 10, ONDO 10, WLD 1 (research/venues.py).
OKX_CONTRACT: dict[str, str] = {
    "BTC": "0.01", "ETH": "0.1", "SOL": "1", "DOGE": "1000",
    "kPEPE": "10000", "WIF": "1", "FARTCOIN": "1", "TRUMP": "0.1",
    "HYPE": "0.1", "ZEC": "0.01", "XRP": "100", "NEAR": "10", "PUMP": "1000", "ENA": "10", "ONDO": "10", "WLD": "1",
}


def canonical_symbol(text: object) -> str | None:
    """The desk's spelling of a symbol, or None. Case may differ (KPEPE -> kPEPE); spaces may not."""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if raw in SYMBOLS:
        return raw
    folded = raw.upper()
    for symbol in SYMBOLS:
        if symbol.upper() == folded:
            return symbol
    return None
TIMEFRAMES: tuple[str, ...] = ("1m", "5m", "10m", "15m", "30m", "1h", "4h", "1d", "1w", "1M")
# Fixed-length timeframes. "1M" is a calendar month (UTC) and "1w" starts Monday 00:00 UTC;
# bars.align() handles both.
TF_SECONDS: dict[str, int] = {"1m": 60, "5m": 300, "10m": 600, "15m": 900, "30m": 1800,
                              "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}

INSUFFICIENT = "insufficient history"   # TrendState.note when there were too few bars

# Also the tiebreak order. "swing" is the 4h breakout held for days to months and "swing1h" the same rule
# read on 1h bars (signals.Strategy._swing).
SETUP_KINDS: tuple[str, ...] = ("breakout", "pullback", "reclaim", "donchian", "reentry", "swing", "swing1h")
# The long-hold kinds and the bars each one reads: its window, its ATR and its one stop basis. A kind's
# settings are strategy.<kind>_lookback and strategy.<kind>_stop_atr.
SWING_TFS: dict[str, str] = {"swing": "4h", "swing1h": "1h"}
# What Telegram calls a book, in the hourly text, in a trade's ping and in the picture; the others go by name.
BOOK_TITLES: dict[str, str] = {"swing": "Long holds", "swing1h": "Long holds 1h", "flow": "Follow the buyers"}
# What a stop rests on. A setup carries a stop for each basis its kind has: 15m and 5m structure for the
# intraday kinds, a multiple of ATR(4h) for swing and of ATR(1h) for swing1h.
STOP_BASES: tuple[str, ...] = ("15m", "5m", "4h", "1h")
REGIMES: tuple[str, ...] = ("trend", "range", "chop", "unknown")
ENTRY_MODES: tuple[str, ...] = ("market", "retest")
EVENT_KINDS: tuple[str, ...] = ("FOMC", "CPI", "NFP", "PCE", "PPI", "other")

# Setup blockers. Safety blockers apply to every book; a book may ignore filter blockers
# (strategy.ignore_blockers).
SAFETY_BLOCKERS: frozenset[str] = frozenset({
    "price_unknown", "stale", "not_ready", "coverage", "room_unknown", "event", "cascade",
    "security", "no_stop"})
FILTER_BLOCKERS: frozenset[str] = frozenset({
    "bias", "leader", "structure", "daily", "regime", "extension", "chase", "funding"})

# Every code a skip Decision (Decision.code) or a Reject may carry. Reports group skips by these.
SKIP_CODES: frozenset[str] = SAFETY_BLOCKERS | FILTER_BLOCKERS | frozenset({
    # signals.passes_variant
    "room", "kind", "score", "confirm", "volume", "hours",
    # risk.plan_trade
    "stop", "band", "leverage", "cost", "loss_cap", "notional",
    # risk.RiskGate.allow and the broker
    "symbol_open", "max_open", "same_direction", "cluster", "daily_loss", "cooldown", "streak", "margin",
    # book and engine
    "used", "moved", "expired", "shutdown", "replayed", "guide",
})

# Why a position (or part of it) was closed. Reports group results by these codes.
EXIT_REASONS: tuple[str, ...] = (
    "stop_initial",     # the first protective stop
    "stop_breakeven",   # the stop after it moved to entry plus costs
    "stop_trail",       # the trailing stop
    "take_profit",      # a profit target filled in full
    "partial",          # a partial profit target (the rest stays open)
    "time",             # time stop or maximum hold
    "trend_flip",       # the tightened stop after the higher-timeframe trend turned
    "event",            # flattened before a high-impact release
    "liquidation",      # the price reached the liquidation price
    "manual",           # an owner command
    "risk_off",         # a protection closed it (for example a gap that could not be replayed)
    "rank_left",        # flow book: the coin left the top or bottom quarter of the ranking
    "cut_back",         # flow book: a part taken off a trade that had grown past twice its share
    "delisted",         # flow book: the venue stopped trading the coin
    "end_of_data",      # a backtest ended with the position open
)
STOP_REASONS: frozenset[str] = frozenset({"stop_initial", "stop_breakeven", "stop_trail", "trend_flip"})
SCRATCH_R = 0.05        # |r_multiple| at or below this is a scratch, neither a win nor a loss


def sign(side: str) -> int:
    """+1 for a long, -1 for a short."""
    if side == "long":
        return 1
    if side == "short":
        return -1
    raise ValueError(f"unknown side {side!r}")


class StoreError(Exception):
    """A database file this code may not use (another schema version, or tables it did not create).
    The file is never altered; the caller stops with this message (docs/PERPS_SPEC.md 6.12, 6.15)."""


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
    src: str = ""                # venue that produced it ("binance", "hyperliquid"); "" = unknown


@dataclass(slots=True)
class Trade:
    """One public trade. side is the TAKER (aggressor) side: "long" = the taker bought."""
    ts: float                    # the venue's time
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
    funding_rate: float | None = None     # the rate accruing now, per funding interval (0.0001 = 0.01%)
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
    kind: str                  # candles | trades | ctx | book | liquidations | funding | calendar | headlines | polymarket
    ok: bool
    last_ts: float | None = None
    detail: str = ""           # for example "blocked in this region (HTTP 451)"
    symbol: str = ""           # set on a per-symbol row (trades); "" for a whole-source row


@dataclass(slots=True)
class TrendState:
    """Direction of one timeframe: +1 up, -1 down, 0 flat. strength is 0..1.

    A state built from too few bars has note == INSUFFICIENT: it is unknown, not flat."""
    tf: str
    direction: int = 0
    strength: float = 0.0
    note: str = ""

    @property
    def known(self) -> bool:
        return self.note != INSUFFICIENT


@dataclass
class Snapshot:
    """Everything the strategy may look at for one symbol at one decision time.

    Field meanings are fixed by docs/PERPS_SPEC.md (section 6.6). None means unknown; `stale`
    names every input that was too old to use and `readiness` every unmet history requirement.
    """
    symbol: str
    ts: float
    price: float | None = None
    venue: str = ""
    trends: dict[str, TrendState] = field(default_factory=dict)
    atr: dict[str, float | None] = field(default_factory=dict)     # decision_tf, 15m, 1h, 4h, 1d
    vwap_24h: float | None = None
    session_vwap: float | None = None                              # since 00:00 UTC, display only
    flow: dict = field(default_factory=dict)
    volume_z: float | None = None
    oi_change_1h: float | None = None                              # fraction
    price_change_1h: float | None = None                           # fraction
    price_change_24h: float | None = None
    funding_8h: float | None = None                                # last settled rate, per 8 h
    funding_now_8h: float | None = None                            # rate accruing now, per 8 h (display)
    book_imbalance: float | None = None
    spread_frac: float | None = None
    liq: dict = field(default_factory=dict)
    cascade: bool | None = None
    regime: str = "unknown"                                        # trend | range | chop | unknown
    bias: float | None = None                                      # -1..1
    coverage: float | None = None                                  # 0..1, known share of trend weight
    structure_15m: int | None = None
    leader: dict = field(default_factory=dict)                     # the coin this one follows (strategy.leaders):
                                                                   # {"symbol", "bias", "push"}; {} = none or unknown
    events: dict = field(default_factory=dict)
    news: dict = field(default_factory=dict)
    polymarket: dict = field(default_factory=dict)
    stale: list[str] = field(default_factory=list)
    readiness: list[str] = field(default_factory=list)


@dataclass
class Setup:
    """A candidate trade the strategy found, blocked or not. It becomes a position only after the
    book's filters (passes_variant), the risk plan and the portfolio checks all pass."""
    symbol: str
    side: str
    ts: float                         # decision time = close of the trigger bar
    kind: str                         # one of SETUP_KINDS
    trigger_id: str                   # one entry per id per book (spec 6.7)
    score: float = 0.0                # 0..100
    entry: float | None = None        # reference price at the decision (Snapshot.price)
    stop: float | None = None         # stop for the kind's first basis: stops["15m"], or a long-hold kind's own
    stops: dict[str, float | None] = field(default_factory=dict)      # basis -> stop price, for the kind's bases
    target: float | None = None       # nearest opposing level beyond entry; None = open sky or unknown
    room_r: dict[str, float | None] = field(default_factory=dict)     # basis -> room in R (inf = open sky)
    level: float | None = None        # the level broken or reclaimed, or the pullback low / high
    level_kind: str = ""              # levels.Level.kind, "pullback", or ""
    atr: float | None = None          # ATR(14) of 15m: the unit of stops, buffers and trails
    coverage: float | None = None
    components: dict[str, float] = field(default_factory=dict)       # each 0..1
    reasons: list[str] = field(default_factory=list)                 # plain-language "why"
    blockers: dict[str, str] = field(default_factory=dict)           # code -> plain-language "why not"
    features: dict = field(default_factory=dict)                     # small digest for the journal

    @property
    def ok(self) -> bool:
        """True when no blocker of any kind is set (a book may still ignore filter blockers)."""
        return not self.blockers

    @property
    def safety_blocked(self) -> bool:
        return any(code in SAFETY_BLOCKERS for code in self.blockers)


@dataclass
class Plan:
    """The sized order for a setup under one book's risk settings (risk.plan_trade)."""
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
    cost_usd: float = 0.0    # fees + stop slippage + entry slippage, USD
    cost_r: float = 0.0      # cost_usd / planned_loss
    cap: float = 0.0         # the planned-loss cap that applied
    basis: str = "15m"       # stop basis
    maker: bool = False      # the entry is a resting limit filled as maker


@dataclass(frozen=True, slots=True)
class Reject:
    """Why something was refused: a stable code from SKIP_CODES and a plain sentence."""
    code: str
    reason: str

    def __str__(self) -> str:
        return self.reason


@dataclass
class PendingOrder:
    """An order waiting for the next price: a market entry, a resting retest limit or a close."""
    kind: str                     # entry | close
    symbol: str
    variant: str
    created_at: float
    expires_at: float | None = None   # entries: when it lapses; None = waits for the next price
    setup: Setup | None = None        # entries
    plan: Plan | None = None          # entries: the plan at the decision (re-planned at the fill)
    limit: float | None = None        # retest entries: the limit price; None = market
    reason: str = ""                  # closes: the EXIT_REASONS code
    fraction: float = 1.0             # closes: share of the open qty
    venue: str = ""                   # entries: the bar venue at the decision (Snapshot.venue)


@dataclass
class Position:
    """An open paper position (isolated margin) in one book."""
    id: str
    variant: str
    symbol: str
    side: str
    opened_at: float
    entry: float             # actual modelled fill
    qty: float               # base units still open
    leverage: float
    margin: float            # USD margin for the open qty (funding moves it)
    stop: float
    initial_stop: float
    liq_price: float
    r_usd: float             # planned loss at entry (one R in USD) for the full original qty
    r_dist: float            # |entry - initial_stop|
    qty0: float | None = None        # qty at entry (partial closes shrink qty, never qty0)
    stop_reason: str = "stop_initial"   # the EXIT_REASONS code a stop hit would carry right now
    fees_paid: float = 0.0           # USD: the entry-fee share of the open qty not yet allocated
    funding_paid: float = 0.0        # USD, the open qty's share; positive = paid out, negative = received
    realized: float = 0.0            # USD net from partial closes already taken (informational)
    high_water: float | None = None  # best price since entry (long: highest, short: lowest)
    low_water: float | None = None   # worst price since entry (long: lowest, short: highest)
    breakeven_done: bool = False
    trail_active: bool = False
    partial_done: bool = False
    partial_px: float | None = None  # partial target price, None = no partial
    partial_pct: float = 0.0         # share of qty0 taken at the partial target
    flipped: bool = False            # the 1h trend turned against it and the stop was tightened
    score: float = 0.0
    kind: str = ""
    trigger_id: str = ""
    venue: str = ""                  # bar venue at the fill
    funding_ts: float = 0.0          # time of the last funding settlement applied (a replay never pays twice)
    checked_t: int = 0               # open time of the last 1m bar check_bar processed (a replay never re-checks)
    meta: dict = field(default_factory=dict)
    # [[time, stop, stop reason], ...] oldest first: the stop in force from each time on, the open's first,
    # the newest 64 kept; a late bar is checked against the stop in force when its minute began (6.10)
    stops: list = field(default_factory=list)

    def __post_init__(self) -> None:
        # Rows saved before these fields existed (or with the old 0.0 defaults) restore correctly.
        if not self.qty0:
            self.qty0 = self.qty
        if not self.high_water:
            self.high_water = self.entry
        if not self.low_water:
            self.low_water = self.entry

    @property
    def notional_at_entry(self) -> float:
        return self.qty * self.entry

    @property
    def riding(self) -> bool:
        """True when the stop sits at or beyond entry: the position can no longer lose more than costs."""
        return sign(self.side) * (self.stop - self.entry) >= 0

    def unrealized(self, px: float) -> float:
        """Gross price P&L of the open qty at px (fees and funding not included)."""
        return sign(self.side) * (px - self.entry) * self.qty


@dataclass
class ClosedTrade:
    """One closed piece of a position (piece 1, 2, ...) or a combined row for a whole position
    (piece 0), with its full cost accounting."""
    id: str                  # the position id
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
    piece: int = 0               # 1, 2, ... for pieces in order; 0 = combined row for the whole position
    trigger_id: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def hold_s(self) -> float:
        return self.closed_at - self.opened_at

    @property
    def outcome(self) -> str:
        """win | loss | scratch (|r| <= SCRATCH_R; by net when R is unknown)."""
        r = self.r_multiple
        if r is None:
            return "win" if self.net > 0 else "loss" if self.net < 0 else "scratch"
        if abs(r) <= SCRATCH_R:
            return "scratch"
        return "win" if r > 0 else "loss"


@dataclass
class Decision:
    """One journal line: what a book did with a setup."""
    ts: float
    symbol: str
    variant: str
    action: str              # enter | skip
    side: str | None = None
    kind: str | None = None
    score: float | None = None
    code: str = ""           # skip: the deciding code (SKIP_CODES); enter: ""
    reason: str = ""         # the deciding reason in plain language
    reasons: list[str] = field(default_factory=list)
    blockers: dict[str, str] = field(default_factory=dict)
    components: dict[str, float] = field(default_factory=dict)
    features: dict = field(default_factory=dict)
    plan: Plan | None = None
    trigger_id: str = ""


@dataclass
class Action:
    """What the exit manager wants done to a position."""
    kind: str                # move_stop | close | flag
    reason: str              # move_stop: the code a hit would carry; close: EXIT_REASONS code;
                             # flag: stop_breakeven | trend_flip | event_protect
    price: float | None = None    # new stop price (move_stop) or reference price (close)
    fraction: float = 1.0         # share of the open qty to close (close only)


@dataclass
class ExitInputs:
    """What the exit manager reads from closed bars (features.exit_inputs), the same live and in a
    backtest."""
    atr: dict[str, float | None] = field(default_factory=dict)   # ATR(14) of 5m, 15m, 1h and 4h
    swing_low_15m: float | None = None      # latest confirmed 15m swing low (left = right = 2)
    swing_high_15m: float | None = None
    trend_1h: int | None = None             # strategy.flip_tf's trend (1h by default): +1 / 0 / -1, None = unknown
    minutes_to_event: float | None = None   # to the next high-impact window; 0 inside one; None = none known
    event_kind: str | None = None


@dataclass
class ShadowOutcome:
    """One shadow trade: a setup followed with base exits whether or not any book took it."""
    trigger_id: str
    symbol: str
    side: str
    kind: str
    ts: float                    # the setup's decision time
    score: float | None
    opened_at: float
    closed_at: float
    entry: float
    exit: float
    net_r: float | None
    reason: str                  # EXIT_REASONS code
    mfe_r: float | None = None
    mae_r: float | None = None
    blockers: list[str] = field(default_factory=list)        # the setup's blocker codes
    verdicts: dict[str, str] = field(default_factory=dict)   # book -> passes_variant code, "" = passes
    components: dict[str, float] = field(default_factory=dict)
    features: dict = field(default_factory=dict)
