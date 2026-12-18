# Perps paper desk — design contract

BTC, ETH and SOL perpetual futures, long and short, scanned around the clock and traded **on paper
only**. Several "books" (variants) trade the same signals side by side in separate simulated
accounts, so the effect of a stricter entry, a wider trail or more leverage shows up like for like.
A backtester replays history through the same code, and an hourly Telegram desk report shows the
results.

This file is the contract between the modules. Shapes live in `ctmc/perps/models.py`, settings
and their defaults in `ctmc/perps/config.py`. If this file and those two disagree, the code wins
and this file gets fixed.

---

## 1. Hard rules (every module)

1. **Paper only.** Nothing signs, sends or holds a real order or a key. No module imports a wallet,
   an exchange private API or an order endpoint. `python -m ctmc perps run` refuses `--live`.
2. **Unknown is not zero.** A missing input is `None` (or an empty dict where the field is a
   dict). It must never count as a confirming signal, and a report shows it as `n/a`, never `0`.
3. **Fail closed on entries, keep managing exits.** Stale or missing critical data blocks new
   entries. Open positions keep their stops; when data returns after a gap, the gap is replayed
   worst-case before new prices are used (section 6.15).
4. **No look-ahead.** A decision at time t uses only bars closed at or before t, and open
   interest, funding and events known at or before t. Entries fill at the next price after the
   decision (next 1m open in a backtest). Trend states use closed bars only, so live and backtest
   compute the same thing.
5. **Network only where named:** `ctmc/perps/feeds/*`, `ctmc/perps/news.py`,
   `ctmc/perps/polymarket.py`, `ctmc/perps/history.py` (downloads) and `ctmc/desk.py`
   (Telegram and DexScreener). Every other module is pure, plus SQLite in `store.py`.
6. **Public repository.** No owner wallet address, transaction signature, per-trade row of the
   owner, dated balance or personal trading record in code, tests, fixtures or docs.
7. **Small machine.** The Azure VM is a B1s (1 vCPU, 1 GiB RAM plus 1 GiB swap). The engine stays
   under about 150 MB: bounded deques, indicators computed over bounded tails, no pandas.
8. **Determinism.** Given the same inputs, every pure function and the backtester give the same
   output. Clocks are injected (`clock=time.time`), never read inside pure code.
9. **Times** are epoch seconds UTC. "Today", daily limits and the time-of-day study use the
   configured timezone (`America/Los_Angeles`, via `zoneinfo`; `tzdata` is a dependency).

---

## 2. Package layout and owners

```
ctmc/perps/
  __init__.py      package doc
  models.py        shared dataclasses                        (foundation, done)
  config.py        defaults, variant merge, validation       (foundation, done)
  bars.py          bar series, multi-timeframe store, align, resample
  indicators.py    pure indicator functions
  regime.py        trend / range / chop, failed breakouts
  features.py      build_snapshot(): everything the strategy sees
  signals.py       Strategy.evaluate(), passes_variant()
  risk.py          liquidation price, plan_trade(), RiskGate
  exits.py         ExitManager (breakeven, trail, time, flip, partial target)
  paper.py         PerpsPaperBroker: isolated-margin accounting, fills, funding, liquidation
  store.py         PerpsStore: SQLite persistence (data/perps.sqlite)
  stats.py         trade statistics shared by reports and the backtester
  feeds/           market data sources and the FeedHub
    __init__.py    FeedHub
    base.py        Source protocol, HTTP error classification, helpers
    hyperliquid.py binance.py bybit.py okx.py
  news.py          macro calendar + RSS headlines (data/perps-intel.sqlite)
  polymarket.py    prediction-market odds (data/perps-intel.sqlite)
  history.py       data.binance.vision downloader and readers
  backtest.py      Backtester (same strategy, exits, risk and broker code)
  charts.py        matplotlib PNG renders (Agg, no pyplot)
  engine.py        PerpsEngine: the 24/7 loop
  cli.py           `python -m ctmc perps run|status|backtest|download|report`
ctmc/desk.py       the hourly Telegram desk report (perps + market + memes + health)
ctmc/checkin.py    CLI wrapper that builds and sends the desk report (kept for compose)
```

---

## 3. Shapes (summary of models.py)

- `Bar(t, o, h, l, c, v, buy_v=None, n=None, closed=True)`: `t` is the open time aligned to the
  timeframe; `buy_v` is taker-buy base volume or `None`.
- `Trade(ts, px, sz, side, source)`: `side` is the **taker** side (`"long"` = taker bought).
- `MarketCtx`: mark, index, mid, `funding_rate` per `funding_interval_h`, open interest (base),
  day volume. Property `funding_8h` normalises funding to 8 hours.
- `BookSnapshot(bids, asks)`: best first, `(px, sz)`. Properties `mid`, `spread_frac`.
- `Liquidation(side, px, sz)`: `side` is the side of the **liquidated position**.
- `FeedStatus(source, kind, ok, last_ts, detail)`.
- `TrendState(tf, direction, strength, note)`: direction +1/-1/0, strength 0..1.
- `Snapshot`: see section 6.4.
- `Setup`: a triggered candidate with stop, target, score, components, reasons, blockers.
- `Plan`: the sized order (risk.plan_trade).
- `Position`, `ClosedTrade`, `Decision`, `Action`.
- `EXIT_REASONS`: `stop_initial, stop_breakeven, stop_trail, take_profit, partial, time,
  trend_flip, liquidation, manual, risk_off`.

Position water marks: `high_water` is the **best** price since entry (long: highest, short:
lowest); `low_water` is the **worst** (long: lowest, short: highest). Both start at the entry.
`qty0` is the size at entry; `stop_reason` is the code a stop hit would carry now (starts
`stop_initial`, becomes `stop_breakeven`, `stop_trail` or `trend_flip` as the stop moves).

---

## 4. Settings (summary of config.py)

`perps_config(cfg)` lays `cfg["perps"]` over `PERPS_DEFAULTS` and validates.
`variant_config(pcfg, name)` returns `{"name", "risk", "strategy", "exits"}`: the base sections
with that variant's overrides. Default books:

| book | what differs |
|---|---|
| `base` | $100 margin, 10x ($1,000 exposure), max planned loss $10, score >= 60, breakeven at +1R, 3xATR(15m) trail after +1R, 4h time stop, 12h max hold |
| `strict` | score >= 75, taker flow must confirm, volume z >= 0.5 |
| `conviction` | leverage by score: 60+ 5x ($5 cap), 72+ 10x ($10 cap), 84+ 20x ($20 cap) |
| `runner` | 4xATR trail, breakeven and trail from +1.5R, no time stop, 24h max hold |
| `night` | only enters 00:00-04:00 Pacific (the owner's old hours) |

**Instant alerts** (`alerts`): between hourly reports the engine sends a short Telegram message
when a coin on `report.meme_watchlist` moves at least `meme_h1_pct` in an hour or
`meme_h24_pct` in a day, when BTC, ETH or SOL moves at least `perps_h1_pct` in an hour, and when
a book listed in `trade_books` opens or closes a paper position. Each coin and direction alerts
at most once per `cooldown_h`, and at most `max_per_hour` alerts go out in any hour. A move is
reported whether or not anything was bought (the owner missed a +10% FARTCOIN hour because
only buys were announced).

---

## 5. Timeframes

`1m 5m 10m 15m 30m 1h 4h 1d 1w 1M`. Fixed lengths in `TF_SECONDS`. `1w` bars start Monday
00:00 UTC (Binance convention). `1M` bars start on the first day of the month, 00:00 UTC.
Decisions are made when a `decision_tf` (default `5m`) bar closes.

---

## 6. Module contracts

### 6.1 bars.py

```python
def align(ts: float, tf: str) -> int
def tf_end(t: int, tf: str) -> int            # open time of the next bar
def resample(bars: Sequence[Bar], tf: str) -> list[Bar]
class BarSeries:                               # one symbol, one timeframe
    def __init__(self, tf: str, maxlen: int)
    closed: deque[Bar]                         # closed bars, oldest first, strictly increasing t
    current: Bar | None                        # the bar still forming (closed=False)
    def add(self, bar: Bar) -> None            # insert/replace a closed bar (backfill); keeps order, drops older than maxlen
    def last(self, n: int) -> list[Bar]        # last n closed bars
class BarStore:                                # all symbols, all timeframes
    def __init__(self, symbols, maxlen: dict[str, int] | None = None)
    def series(self, symbol: str, tf: str) -> BarSeries
    def closed(self, symbol: str, tf: str, n: int | None = None) -> list[Bar]
    def on_trade(self, symbol: str, trade: Trade) -> dict[str, list[Bar]]   # bars closed by it, per tf
    def on_bar_1m(self, symbol: str, bar: Bar) -> dict[str, list[Bar]]     # a closed 1m bar (backtest / REST)
    def flush(self, symbol: str, now: float, grace_s: float = 2.0) -> dict[str, list[Bar]]
    def seed(self, symbol: str, tf: str, bars: Sequence[Bar]) -> None      # closed history from REST/files
    def last_price(self, symbol: str) -> float | None
```

- Derivation chain: `1m -> 5m, 10m, 15m, 30m, 1h, 4h, 1d` and `1d -> 1w, 1M`. A derived bar's
  `o` is its first child's open, `h`/`l` the extremes, `c` the last child's close, `v` the sum,
  `buy_v` the sum (None if any child's is None), `n` the sum (None if any is None).
- A derived bar closes when the child that completes its period closes. If a gap skips that
  child, it closes when the first child of a later period arrives.
- `on_trade` builds the 1m bar from trades: `buy_v` sums taker-buy sizes (known zero when no
  buys). A trade older than the current 1m bar's open is ignored and counted
  (`late_trades` attribute); it never rewrites history.
- Gaps: when a trade arrives `k` minutes after the last 1m bar, up to 3 empty minutes are filled
  with flat zero-volume bars (`o=h=l=c=` previous close, `v=0`, `buy_v=0`). Longer gaps are not
  invented; the FeedHub backfills them from REST and `on_bar_1m` replays them in order.
- `flush(now)` closes the forming 1m bar once `now >= tf_end + grace_s`, so 5m decisions happen
  on time even if no trade arrives right at the boundary.
- `seed` loads closed history for one timeframe (oldest first). Seeding must not create
  duplicate or out-of-order bars; a later `on_bar_1m` for a period already closed is ignored.
- Default `maxlen`: 1m 1500, 5m 2000, 10m 1000, 15m 2000, 30m 1000, 1h 1000, 4h 600, 1d 600,
  1w 300, 1M 120.
- Invariant (test it): feeding a 1m history through `on_bar_1m` yields the same closed bars per
  timeframe as `resample` of the same history.

### 6.2 indicators.py (pure, None when there is too little data)

```python
def ema(values: Sequence[float], period: int) -> list[float | None]   # SMA seed, alpha 2/(n+1)
def ema_last(values, period) -> float | None                          # bounded-tail fast path
def true_ranges(bars) -> list[float]
def atr(bars, period: int = 14) -> float | None                       # Wilder RMA, needs period+1 bars
def vwap(bars) -> float | None                                        # typical price (h+l+c)/3, volume weighted; None if volume 0
def session_vwap(bars_1m, now, anchor="utc_day") -> float | None
def swing_points(bars, left=2, right=2) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]
def trend_state(bars, tf, fast=20, slow=50) -> TrendState
def buy_ratio(bars) -> float | None                                   # sum(buy_v)/sum(v); None if any buy_v None or volume 0
def cvd_slope(bars) -> float | None                                   # least-squares slope of cumulative (2*buy_v - v), / mean volume
def volume_z(bars_15m, now, tz: str, days: int = 14) -> float | None  # last closed 15m volume vs the same Pacific slot on prior days
def wick_profile(bar) -> dict                                         # {"upper", "lower", "body"} as fractions of the range (0 when range 0)
def book_imbalance(book, within: float = 0.005) -> float | None       # (B-A)/(B+A) of sizes within +-0.5% of mid
def adx(bars, period: int = 14) -> float | None                       # Wilder ADX, needs 2*period+1 bars
def efficiency_ratio(closes, n: int) -> float | None                  # |c[-1]-c[-n-1]| / sum |diff|
def donchian(bars, n: int) -> tuple[float, float] | None
```

- `trend_state`: needs `slow + 5` closed bars, else `TrendState(tf, 0, 0.0, "insufficient
  history")`. Direction +1 when `close > ema_fast > ema_slow` and `ema_fast` rose over the last 5
  bars; -1 for the mirror; else 0. Strength = `clamp(|ema_fast - ema_slow| / (2 * ATR14), 0, 1)`
  when direction != 0, else 0.
- `swing_points`: a pivot high at i has `h[i]` strictly above the `left` bars before and the
  `right` bars after; the last `right` bars can never be pivots.
- `volume_z`: slots by local time of day (DST-correct via zoneinfo). Robust z = `(v - median) /
  (1.4826 * MAD)`; if MAD is 0 use mean/std; if std is 0 or fewer than 5 prior days have the
  slot, return None.
- All of these must work on bounded tails: callers pass at most a few hundred bars.

### 6.3 regime.py

```python
def classify(bars_15m, bars_1h) -> str        # "trend" | "range" | "chop" | "unknown"
def recent_failed_breakout(bars, side: str, lookback: int = 24, n: int = 12, within: int = 2) -> bool
```

- `chop`: efficiency ratio of the last 20 15m closes < 0.15 and the mean of
  `upper + lower` wick fractions over the last 12 15m bars > 0.55.
- `trend`: ADX(14) on 1h >= 22 and the 15m efficiency ratio >= 0.30.
- `range`: ADX(14) on 1h < 18 (and not chop).
- otherwise, or with too little data: `unknown`.
- `recent_failed_breakout(long)`: within the last `lookback` bars a bar closed above the high of
  the `n` bars before it, and one of the next `within` bars closed back below that high. Mirror
  for short.

### 6.4 features.py — the Snapshot

```python
def build_snapshot(symbol: str, now: float, bars: BarStore, pcfg: dict, *,
                   ctx: MarketCtx | None = None, oi_1h_ago: float | None = None,
                   book: BookSnapshot | None = None,
                   liquidations: Sequence[Liquidation] = (), liq_ok: bool = False,
                   events: dict | None = None, news: dict | None = None,
                   polymarket: dict | None = None, stale: Sequence[str] = ()) -> Snapshot
def htf_bias(trends: dict[str, TrendState], weights: dict[str, float]) -> float   # -1..1
```

Snapshot keys (fixed):

- `price`: the last trade price (forming 1m close, else last closed 1m close).
- `trends`: a `TrendState` for every timeframe.
- `atr`: ATR(14) for `5m, 15m, 1h, 4h, 1d` (None when short).
- `vwap`: session VWAP since 00:00 UTC from 1m bars.
- `flow`: `{"buy_ratio_5m", "buy_ratio_15m", "buy_ratio_1h", "cvd_slope_30m"}` from closed 1m bars.
- `volume_z`: `indicators.volume_z` on 15m bars.
- `oi_change_1h`: `(ctx.open_interest - oi_1h_ago) / oi_1h_ago` when both are known.
- `price_change_1h`, `price_change_24h`: fractions from closed 1m / 15m bars.
- `funding_8h`: `ctx.funding_8h`.
- `book_imbalance`, `spread_frac`: from the book.
- `liq`: `{}` unless `liq_ok`. Else `{"long_usd_5m", "short_usd_5m", "long_usd_15m",
  "short_usd_15m", "long_usd_1h", "short_usd_1h", "climax"}`. `climax` is True when the last 5
  minutes' total exceeds both 3x the average 5-minute total of the last 6 hours and a floor
  (BTC $3M, ETH $1.5M, SOL $0.75M).
- `regime`: `regime.classify`.
- `events`: `{}` when the calendar is unavailable; else `{"blackout", "next_title", "next_ts",
  "minutes_to_next", "impact"}`.
- `news`: `{}` when unavailable; else `{"count_1h", "sentiment_1h", "security_alert", "top"}`.
- `polymarket`: `{}` when unavailable; else group name -> list of `{"question", "price", "d1h",
  "d24h"}`, plus `"fed_cut_next"` and `"fed_cut_d24h"` (None if unknown).
- `stale`: names from the engine (`trades`, `bar_1m`, `ctx`, `book`, `liquidations`,
  `calendar`, `headlines`, `polymarket`).

`htf_bias`: `sum(w * dir * (0.5 + 0.5 * strength)) / sum(w)` over the weighted timeframes; a
timeframe with `note == "insufficient history"` drops out of both sums; 0.0 when none remain.

### 6.5 signals.py — the owner's method, made explicit

```python
class Strategy:
    def __init__(self, strategy_cfg: dict, decision_tf: str = "5m")
    def evaluate(self, snap: Snapshot, bars: BarStore) -> list[Setup]   # 0, 1 or 2 setups (one per side)
def passes_variant(setup: Setup, snap: Snapshot, strategy_cfg: dict, tz: str) -> tuple[bool, str]
```

The owner trades momentum with the higher-timeframe trend, reads the wicks and who is
buying, puts the stop where the idea is wrong and a loss is affordable, and follows the price
with the stop once it pays. `evaluate` returns a Setup only when a trigger fired on the last
closed decision-timeframe bar, blocked or not, so the journal can say why a trigger was skipped.

**Triggers** (decision timeframe `D`, last closed bar `b`, `N = breakout_lookback`):

- *breakout long*: `b.c` above the highest high of the `N` bars before `b`, and `b.c > b.o`.
  Short: below the lowest low, `b.c < b.o`.
- *pullback long*: 15m and 1h trends both +1; one of the last 3 `D` bars had its low within
  `0.3 * ATR(15m)` of EMA20(15m) or of VWAP (whichever is the closer level below price); `b.c`
  above the previous bar's high and above EMA20(15m). Mirror for short.
- If both fire for a side, keep the one with the higher setup component.
- `trigger_id = f"{symbol}:{side}:{kind}:{b.t}"`.

**Stop**: breakout = the lowest low of the last 3 `D` bars minus `0.2 * ATR(D)` (mirror for
short); pullback = the lowest low of the last 4 bars minus `0.25 * ATR(D)`. If the stop is
closer than `min_stop_pct` of the entry (risk section), widen it to exactly that distance.
Entry reference = `snap.price`.

**Target (room check)**: the nearest pivot (left = right = 3) above `entry + 0.1 * ATR(1h)` among
the last 200 1h bars and the last 200 4h bars (a pivot low below, for a short). None means open
sky. `room_r = |target - entry| / |entry - stop|`.

**Components** (each 0..1):

- `trend = clamp(s * bias, 0, 1)` where `s` is +1/-1 and `bias = htf_bias(...)`.
- `setup`: breakout starts 0.6, +0.2 when `b` closed in its top 25% of range (bottom 25% for a
  short), +0.2 when `b.v >= 1.5 *` the mean volume of the 20 bars before; pullback starts 0.6,
  +0.2 when `b` has a rejection wick (lower wick >= 40% of range for a long), +0.2 when the
  pullback held EMA50(15m). Then -0.3 when the extension `|price - vwap| / ATR(15m)` > 1.5.
  Clamp 0..1.
- `flow`: with `br = flow.buy_ratio_15m` (None -> 0 and the reason "taker flow unavailable"):
  `ratio_part = clamp(s * (br - 0.5) / 0.10, 0, 1)`; with `cvd_slope_30m` known,
  `flow = 0.7 * ratio_part + 0.3 * (1 if sign(cvd) == s else 0)`, else `flow = ratio_part`.
- `participation = clamp((volume_z + 0.5) / 2.5, 0, 1)`, 0 when `volume_z` is None.
- `positioning = 0.6 * oi_part + 0.4 * funding_part`: `oi_part` 1 when `price_change_1h` and
  `oi_change_1h` both agree with `s` (new positions), 0.4 when price agrees but OI fell, 0 when
  price disagrees or either is None; `funding_part` 1 when `|funding_8h| <= 0.0001`, 0 when
  `s * funding_8h > funding_crowded_8h`, linear in between (funding paid by the other side
  counts as 1), 0 when None.
- `context` starts 1.0: regime `range` -0.4, `unknown` -0.2; an opposing rejection wick on the
  last closed 15m bar (upper wick >= 50% of range for a long, lower for a short) -0.4;
  `book_imbalance <= -0.3` against the side -0.2; a recent failed breakout on `D` -0.3. Clamp
  0..1.
- `score = sum(weights[k] * component[k])`, rounded to 0.1.

**Blockers** (any one means never enter; the Setup is still returned):

- `price` is None, or `trades` / `bar_1m` is in `stale`: "data stale: ...".
- `s * bias < bias_min`: "against the higher-timeframe trend (bias +0.12)".
- extension > `max_extension_atr`: "too extended: 2.8 ATR from VWAP".
- regime `chop` and `chop_blocks`.
- `events.blackout` True: "CPI in 22 min: no new entries around high-impact releases".
- `liq.climax` True: "liquidation cascade in progress: wait for it to settle".
- `s * funding_8h > 2 * funding_crowded_8h`: "funding crowded: +0.12%/8h".
- `room_r < min_rr`: "only 1.4R of room to the 1h level at 98,950".
- `news_guard == "enforce"` and `news.security_alert` names this symbol.
- ATR(D) or ATR(15m) is None: "not enough history yet".

**Reasons**: one short plain line per component, for example "Higher timeframes up: 1w ▲ 1d ▲
4h ▲ 1h ▲ (bias +0.82)", "5m closed above the 1h high 98,450 on 1.7x volume", "Buyers took 58% of
taker volume over 15m", "Volume +1.8σ for 09:00 PT", "OI +1.2% in 1h with price up: new
longs", "Funding +0.004%/8h: not crowded", "Trending (ADX 27)", "3.1R of room to 99,900".
`features` digest: `bias, room_r, ext_atr, buy_ratio_15m, cvd_slope_30m, volume_z,
oi_change_1h, funding_8h, regime, spread_frac`.

**passes_variant** (in order, first failure wins): blockers -> score below `min_score` ->
`require_flow` with `buy_ratio_15m` None or `flow < 0.5` -> `min_volume_z` set and volume_z None
or lower -> `hours_pt` set and the local hour of `setup.ts` outside `[start, end)` (wraps
when start > end). Returns `(True, "")` or `(False, reason)`.

### 6.6 risk.py

```python
def liquidation_price(side: str, entry: float, leverage: float, mmr: float) -> float
def plan_trade(setup: Setup, risk_cfg: dict, costs: dict, mmr: float, max_leverage: float,
               spread_frac: float | None = None, price: float | None = None) -> Plan | str
class RiskGate:
    def __init__(self, risk_cfg: dict, tz: str)
    def allow(self, broker, setup: Setup, now: float) -> tuple[bool, str]
```

- Isolated liquidation (fees ignored): long `entry * (1 - 1/L) / (1 - mmr)`, short
  `entry * (1 + 1/L) / (1 + mmr)`. Requires `L >= 1` and `0 < mmr < 1/L`.
- `plan_trade` (`price` overrides `setup.entry`, used when re-planning at the actual fill):
  1. leverage and cap: `risk.leverage` and `risk.max_loss_usd`; when `leverage_by_score` is
     non-empty, the highest band whose min score <= `setup.score` (below the first band:
     reject "score below the lowest leverage band").
  2. leverage above `max_leverage` for the symbol: reject (never clamp silently).
  3. `slip = entry_slippage_bps / 1e4 + (spread_frac / 2 if known else 0)`;
     `fill = ref * (1 + s * slip)`.
  4. stop must be on the losing side of the fill, and `|fill - stop| / fill >= min_stop_pct`.
  5. `stop_fill = stop * (1 - s * stop_slippage_bps / 1e4)`.
  6. `notional = margin_usd * leverage`, `qty = notional / fill`.
  7. `fees_est = notional * taker_fee + qty * stop_fill * taker_fee`;
     `planned_loss = qty * s * (fill - stop_fill) + fees_est`.
  8. liquidation: `liq = liquidation_price(...)`; reject unless the stop sits between the fill
     and the liquidation price and `|fill - stop| <= |fill - liq| / liq_buffer`.
  9. `size_mode == "fixed"`: reject when `planned_loss > max_loss` ("planned loss $12.40 is over
     the $10.00 cap"). `size_mode == "fit"`: scale qty, notional, margin and fees by
     `max_loss / planned_loss`; reject if the notional falls below `min_notional_usd`.
  Rejections are plain-language strings.
- `RiskGate.allow` (per book; the broker exposes `positions`, `recent_trades()` and the
  realized net of the current local day):
  one position per symbol; `max_open_positions`; `max_same_direction`; daily loss (realized net
  of the local day <= `-daily_loss_usd` pauses entries until local midnight); cooldown after a
  losing close on the same symbol and side (`cooldown_after_loss_min`); losing streak (the last
  `losing_streak_pause[0]` closed positions all lost and the last one closed less than
  `losing_streak_pause[1]` minutes ago). Free margin is checked by the broker.

### 6.7 exits.py

```python
class ExitManager:
    def __init__(self, exits_cfg: dict, costs: dict)
    def on_bar_close(self, pos: Position, bar: Bar, atr_trail: float | None,
                     trend_1h: int | None, now: float) -> list[Action]
    def partial_price(self, pos: Position) -> float | None
```

Called once per closed 1m bar per open position, **after** the broker checked that bar for
stop, liquidation and partial fills. It updates the water marks from `bar.h`/`bar.l`, then:

1. `fav_r = s * (high_water - entry) / r_dist`.
2. max hold: `now - opened_at >= max_hold_h * 3600` -> `close("time")`.
3. time stop: `now - opened_at >= time_stop_h * 3600` and `fav_r < time_stop_min_r` ->
   `close("time")`.
4. breakeven: not yet done and `fav_r >= breakeven_at_r` -> stop to
   `entry + s * entry * (2 * taker_fee + stop_slippage_bps / 1e4)` (a breakeven stop-out nets
   about $0), reason `stop_breakeven`.
5. trail: `fav_r >= trail_after_r` and `atr_trail` known -> `dist = max(trail_atr_mult *
   atr_trail, min_trail_r * r_dist)` (`flip_tighten_atr` instead of `trail_atr_mult` once
   flipped); candidate `high_water - s * dist`, reason `stop_trail` (`trend_flip` once flipped).
6. trend flip: `trend_1h == -s` and not yet flipped -> mark flipped and tighten to
   `bar.c - s * max(flip_tighten_atr * atr_trail, min_trail_r * r_dist)`, reason `trend_flip`.
- A stop only ever moves in the trade's favour and always stays on the losing side of `bar.c`.
  One `move_stop` per call at most (the tightest valid candidate wins; its reason is kept).
- `partial_price`: `entry + s * partial_at_r * r_dist` when `partial_at_r` is set and the
  partial is not done, else None.
- A close action's fill is the next price (next 1m open in a backtest) with entry-style
  slippage and the taker fee.

### 6.8 paper.py

```python
class PerpsPaperBroker:
    def __init__(self, variant: str, costs: dict, starting_equity: float,
                 store: PerpsStore | None = None, clock=time.time)
    positions: dict[str, Position]              # by symbol
    realized: float                             # cumulative net of closed pieces
    def restore(self) -> None                   # reload open positions and realized net from the store
    def equity(self, marks: dict[str, float]) -> float
    def free_margin(self) -> float
    def day_net(self, now: float, tz: str) -> float
    def recent_trades(self, n: int = 20) -> list[ClosedTrade]   # final closes, newest last
    def open(self, plan: Plan, setup: Setup, ts: float) -> Position | str   # str = refusal reason
    def check_tick(self, symbol: str, px: float, ts: float) -> list[ClosedTrade]
    def check_bar(self, symbol: str, bar: Bar, ts: float) -> list[ClosedTrade]
    def check_liquidation(self, symbol: str, mark: float, ts: float) -> ClosedTrade | None
    def close(self, symbol: str, px: float, ts: float, reason: str, fraction: float = 1.0,
              maker: bool = False, slip: bool = True) -> ClosedTrade
    def move_stop(self, symbol: str, new_stop: float, reason: str, ts: float) -> bool
    def apply(self, symbol: str, actions: list[Action], px: float, ts: float) -> list[ClosedTrade]
    def apply_funding(self, symbol: str, rate: float, mark: float, ts: float) -> float
```

- `open`: refuses when the symbol is already open or `plan.margin + entry fee > free_margin()`.
  Fill = `plan.fill`; entry fee = `plan.notional * taker_fee`. Water marks start at the fill.
  `qty0 = qty`, `r_usd = plan.planned_loss`, `r_dist = |fill - stop|`.
- Stop fills: long stop hit when `px <= stop` (tick) or `bar.l <= stop` (bar). Fill =
  `min(stop, px)` (tick) or `min(stop, bar.o)` when the bar opened through it (gap), times
  `(1 - stop_slippage_bps / 1e4)`; mirror for short. Reason = `pos.stop_reason`.
- Liquidation: long when `mark <= liq_price` (live) or when a bar **opens** at or through it
  (gap; a continuous move hits the stop first because the stop sits between entry and
  liquidation). Accounting: exit = liq price, `gross = -margin` of the closed share (the whole
  isolated margin is lost), fees and funding as paid; reason `liquidation`.
- Partial target: `px >= partial_price` (tick) or `bar.h > partial_price` (bar) fills
  `partial_pct` of `qty0` at the target with the **maker** fee, reason `partial`. If a bar
  reaches both the stop and the target, the stop wins (worst case) and no partial fills.
- Piece accounting for a close of fraction `f` of the open qty: `gross = f*qty * s * (exit -
  entry)`; `fees` = `f * fees_paid` (its share of entry and earlier fees) + this exit fee;
  `funding = f * funding_paid`; `net = gross - fees - funding`; `r_multiple = net / (r_usd *
  closed_qty / qty0)`; then the position keeps `(1 - f)` of qty, margin, fees_paid and
  funding_paid, and `realized += net`. `mfe_r`/`mae_r` from the water marks.
- `apply_funding`: `payment = qty * mark * rate * s` (positive = paid; longs pay positive
  funding). Adds to `funding_paid`, recorded in the store.
- `equity(marks) = starting_equity + realized + sum(open: unrealized(mark) - fees_paid -
  funding_paid)`; a symbol without a mark uses its entry. `free_margin() = starting_equity +
  realized - sum(open: margin + fees_paid + funding_paid)`.
- Every state change is written to the store atomically (position row, fill row and trade row
  in one transaction) when a store is attached. Ids: `f"{variant}-{symbol}-{int(ts*1000)}"`.

### 6.9 store.py — data/perps.sqlite

```python
class PerpsStore:
    def __init__(self, path: str | Path = ":memory:", readonly: bool = False)
    def open_position(self, pos: Position, fill: dict) -> None
    def update_position(self, pos: Position) -> None
    def close_position(self, trade: ClosedTrade, fill: dict, remaining: Position | None) -> None
    def positions(self, variant: str | None = None) -> list[Position]
    def trades(self, variant=None, since=None, until=None, final_only=False) -> list[ClosedTrade]
    def realized(self, variant: str) -> float
    def record_funding(self, ts, variant, position_id, symbol, rate, payment, pos: Position) -> None
    def record_decision(self, d: Decision) -> None
    def decisions(self, since=None, variant=None, limit=500) -> list[Decision]
    def record_equity(self, ts, variant, equity, realized, unrealized, open_positions) -> None
    def equity_series(self, variant: str, since: float | None = None) -> list[tuple[float, float]]
    def save_bars(self, symbol: str, tf: str, bars: Sequence[Bar]) -> None
    def bars(self, symbol: str, tf: str, since: float | None = None) -> list[Bar]
    def set_feed_status(self, st: FeedStatus) -> None
    def feed_statuses(self) -> list[FeedStatus]
    def put(self, key: str, value) -> None      # JSON
    def get(self, key: str, default=None)
    def prune(self, now: float) -> None         # decisions 90 d, bars 8 d, fills/equity/funding 400 d
    def close(self) -> None
```

- WAL, `synchronous=NORMAL`, `PRAGMA user_version = 1`. Readonly opens use
  `file:...?mode=ro` URIs and never create the file.
- Positions are stored as JSON of the dataclass; unknown keys are ignored and missing keys take
  the dataclass default when reading, so newer and older versions read each other.
- Tables: `positions(id PK, variant, symbol, data, updated_at)`, `trades(id, piece, ... PK(id,
  piece))` with one row per closed piece, `fills`, `decisions`, `equity`, `funding`,
  `bars(symbol, tf, t, ..., PK(symbol, tf, t))`, `feed_status(source, kind PK)`, `kv`.

### 6.10 stats.py

```python
def positions_from_pieces(trades: Sequence[ClosedTrade]) -> list[dict]   # one row per position id
def summarize(trades: Sequence[ClosedTrade], starting_equity: float, tz: str) -> dict
def equity_curve(trades: Sequence[ClosedTrade], starting_equity: float) -> list[tuple[float, float]]
```

`summarize` keys: `trades, wins, losses, win_rate, net, gross, fees, funding, avg_win,
avg_loss, profit_factor (None without losses), expectancy, expectancy_r, max_drawdown,
max_drawdown_pct, best, worst, longest_losing_streak, avg_hold_h, liquidations, by_reason
{code: {n, net}}, by_symbol, by_side, by_hour (local hour of entry: {n, net}), by_kind`.
A "trade" is a position (all its pieces); `by_reason` counts each piece under its own code.
Empty input gives zeros and None ratios, never an exception.

### 6.11 feeds/ — market data

```python
# base.py
class Blocked(Exception)        # the venue refuses this region (HTTP 451, CloudFront 403, ...)
class RateLimited(Exception)
def classify_http(status: int, body: str) -> str   # "ok" | "blocked" | "rate_limited" | "error"
class Source(Protocol):
    name: str
    async def candles(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]
    async def ctx(self, symbols: Sequence[str]) -> dict[str, MarketCtx]
    async def book(self, symbol: str) -> BookSnapshot
    async def stream_trades(self, symbols, on_trade) -> None        # until cancelled; raises Blocked
    async def stream_liquidations(self, symbols, on_liq) -> None
# __init__.py
class FeedHub:
    def __init__(self, pcfg: dict, http: httpx.AsyncClient, *, on_trade, on_ctx, on_book,
                 on_liquidation, on_bars, clock=time.time, connect=None, sleep=asyncio.sleep)
    async def backfill(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]
    async def run(self, symbols: Sequence[str]) -> None             # never raises except CancelledError
    def status(self) -> list[FeedStatus]
    def liq_ok(self) -> bool
```

- Symbols map per venue: Hyperliquid `BTC`, Binance and Bybit `BTCUSDT`, OKX `BTC-USDT-SWAP`.
- Order per kind from `pcfg["sources"]`. A source that raises `Blocked` is skipped for
  `blocked_retry_hours` and its status reads "blocked in this region (HTTP 451)". Errors back
  off exponentially (1 s doubling to 60 s). Rate limits back off at least 30 s.
- Trades: one stream per symbol from the first working source; on failure fall back to the
  next. On reconnect after more than 90 s, backfill the missed 1m bars from REST and deliver
  them through `on_bars(symbol, "1m", bars)` before new trades.
- Polls: ctx every 15 s (one call for all symbols where the venue allows), book every 10 s.
- Liquidations: every configured liquidation source runs at once (Binance `!forceOrder@arr`,
  Bybit `allLiquidation.<SYM>`, OKX `liquidation-orders` SWAP); `liq_ok()` is True while at least
  one is connected and not stale. Binance sends at most one liquidation per symbol per second,
  so its totals are a floor; reports say so.
- Validate every field (finite, positive prices and sizes, sane timestamps); drop bad rows and
  count them. Never let one bad message kill a stream.
- Hyperliquid: `POST https://api.hyperliquid.xyz/info` with `candleSnapshot` (max 5000 bars,
  intervals include 1m 5m 15m 30m 1h 4h 1d 1w 1M; no taker-buy volume: `buy_v=None`),
  `metaAndAssetCtxs` (mark `markPx`, oracle `oraclePx`, `midPx`, hourly `funding`,
  `openInterest`, `dayNtlVlm`, index-aligned with `universe`), `l2Book`. WebSocket
  `wss://api.hyperliquid.xyz/ws`, subscribe `{"method":"subscribe","subscription":{"type":"trades","coin":"BTC"}}`,
  messages `{"channel":"trades","data":[{"coin","side","px","sz","time",...}]}`; `side` "B" =
  taker bought, "A" = taker sold (VERIFY against live data); send `{"method":"ping"}` every 30 s.
- Binance USD-M: `https://fapi.binance.com` `/fapi/v1/klines` (index 9 = taker-buy base
  volume), `/fapi/v1/premiumIndex` (`markPrice`, `indexPrice`, `lastFundingRate`), `/fapi/v1/openInterest`,
  `/fapi/v1/depth`; WebSocket `wss://fstream.binance.com/stream?streams=btcusdt@aggTrade/...`
  (`m` true = buyer was maker = taker sold), liquidations `wss://fstream.binance.com/ws/!forceOrder@arr`
  (`o.S == "SELL"` = a long was liquidated). Funding interval 8 h unless `/fapi/v1/fundingInfo`
  says otherwise. HTTP 451 = blocked.
- Bybit v5: `wss://stream.bybit.com/v5/public/linear`, `{"op":"subscribe","args":["allLiquidation.BTCUSDT"]}`;
  data rows `{"T","s","S","v","p"}`; `S == "Buy"` = a long was liquidated (VERIFY). Ping
  `{"op":"ping"}` every 20 s. HTTP 403 from CloudFront = blocked.
- OKX v5: `wss://ws.okx.com:8443/ws/v5/public`, `{"op":"subscribe","args":[{"channel":"liquidation-orders","instType":"SWAP"}]}`;
  keep `instId` in `BTC-USDT-SWAP, ETH-USDT-SWAP, SOL-USDT-SWAP`; `details[].posSide` (or
  `side == "sell"` in net mode) gives the liquidated side; `sz` is contracts (BTC 0.01, ETH 0.1,
  SOL 1 per contract). Send `"ping"` text every 25 s.
- Tests use recorded-shape fixtures and `httpx.MockTransport`; WebSockets through an injected
  `connect`. No real network.

### 6.12 news.py and polymarket.py — data/perps-intel.sqlite (observation first)

```python
class NewsMonitor:
    def __init__(self, ncfg: dict, http: httpx.AsyncClient, path: str | Path, clock=time.time)
    async def poll_calendar(self) -> int
    async def poll_headlines(self) -> int
    async def run(self) -> None
    def event_state(self, now: float, blackout_min: Sequence[float]) -> dict   # Snapshot.events or {}
    def features(self, symbol: str, now: float) -> dict                       # Snapshot.news or {}
    def recent(self, n: int = 5, since: float | None = None) -> list[dict]
    def upcoming(self, now: float, hours: float = 24) -> list[dict]
    def status(self) -> list[FeedStatus]
class PolymarketWatch:
    def __init__(self, pmcfg: dict, http: httpx.AsyncClient, path: str | Path, clock=time.time)
    async def poll(self) -> int
    async def run(self) -> None
    def features(self, now: float) -> dict                                     # Snapshot.polymarket or {}
    def top(self, now: float, n: int = 4) -> list[dict]
    def status(self) -> list[FeedStatus]
```

- Calendar: Forex Factory weekly JSON (`title, country, date` ISO with offset, `impact,
  forecast, previous`). Keep `country == "USD"` and `impact == "High"`. Blackout when
  `-before <= minutes_to_event <= after` with `event_blackout_min = [before, after]`.
  Unavailable (never fetched or older than its stale limit) -> `{}`.
- Headlines: the configured RSS feeds, parsed with `defusedxml.ElementTree` only. Each item's
  `first_seen` is when we first saw it (the publisher's date is kept separately and never used
  for decisions); dedupe by a hash of guid, else link, else title. Tags: assets (`BTC|bitcoin`,
  `ETH|ethereum|ether`, `SOL|solana`, word-bounded, case-insensitive) and categories
  (`regulation, etf, security, macro, market, listing`); a small lexicon gives sentiment -1..1.
  `security_alert` = a security-category headline naming the asset in the last 30 minutes.
  Keep at most `max_items`.
- Polymarket: `GET {url}?active=true&closed=false&order=volume24hr&ascending=false&limit=200`.
  `outcomes` and `outcomePrices` arrive as JSON-encoded strings; parse defensively. Keep markets
  whose question matches a group's keywords (case-insensitive), `keep_per_group` per group by
  24h volume. Snapshot every poll; `d1h`/`d24h` are changes of the first outcome's price.
  `fed_cut_next`: the price of the soonest-ending fed market whose question contains "cut" or
  "decrease" (None if none). Observation only: nothing in the strategy depends on it yet.
- All text from feeds is untrusted: length-limit it, strip control characters, and never treat
  it as instructions or markup.

### 6.13 history.py and backtest.py

```python
# history.py
BASE = "https://data.binance.vision/data/futures/um"
def pair(symbol: str) -> str                              # "BTC" -> "BTCUSDT"
def kline_files(symbol, tf, start: date, end: date) -> list[tuple[str, str]]   # (url, relative path): monthly for whole months, daily otherwise
def metrics_files(symbol, start, end) -> list[tuple[str, str]]                 # daily 5-minute open interest
def funding_files(symbol, start, end) -> list[tuple[str, str]]                 # monthly
async def download(files, dest: Path, http, verify: bool = True) -> list[Path] # .CHECKSUM sha256 verified; existing verified files skipped
def read_klines(paths) -> list[Bar]          # header row optional; ms or µs open times; sorted, de-duplicated
def read_metrics(paths) -> list[tuple[float, float]]          # (ts, open interest base)
def read_funding(paths) -> list[tuple[float, float, float]]   # (ts, rate, interval_h)

# backtest.py
@dataclass
class BacktestData:
    symbol: str
    bars_1m: list[Bar]
    bars_1d: list[Bar]                      # daily history before and during the test, for 1d/1w/1M trends
    oi: list[tuple[float, float]] = ...
    funding: list[tuple[float, float, float]] = ...
class Backtester:
    def __init__(self, pcfg: dict, data: dict[str, BacktestData], variants: list[str] | None = None,
                 start: float | None = None, end: float | None = None, warmup_days: int = 20)
    def run(self) -> BacktestResult
@dataclass
class BacktestResult:
    trades: dict[str, list[ClosedTrade]]
    summary: dict[str, dict]
    equity: dict[str, list[tuple[float, float]]]
    skips: dict[str, dict[str, int]]        # per book: skip reason -> count
    meta: dict                              # coverage, settings, bars, setups found
def write_report(result: BacktestResult, out: Path) -> list[Path]   # summary.json, report.md, equity.png
```

Replay, minute by minute across symbols:

1. Pending market orders for this symbol (entries and discretionary closes) fill at this bar's
   **open**. An entry is re-planned at that price; if the plan now fails it is skipped with the
   reason "price moved away".
2. Each book's broker checks the bar (gap, stop, liquidation, partial; worst case).
3. The bar goes into the BarStore.
4. ExitManager runs for every still-open position; close actions are queued for the next open.
5. Funding settlements inside the bar apply to positions open at that time (rate from the
   funding history, mark = bar close).
6. When a decision bar closed: snapshot (OI at or before now; funding = the last settled rate;
   no calendar, news, liquidations or book history: those stay unknown), `Strategy.evaluate`,
   then per book `passes_variant -> plan_trade -> RiskGate.allow`; passing entries are queued.
7. At the end, open positions close at the last close with reason `time`, `meta.end_of_data`.

The first `warmup_days` feed indicators only. `meta` lists what data each run had (bars, OI
coverage, funding coverage) so a report never implies an input it did not have. A year of 1m
data for three symbols must run in minutes on one core.

### 6.14 charts.py and the desk report

```python
# charts.py (matplotlib.figure.Figure + Agg canvas only; never pyplot; returns None when matplotlib is missing)
def desk_chart(bars: dict[str, list[Bar]], trades: Sequence[ClosedTrade], positions: Sequence[Position],
               equity: dict[str, list[tuple[float, float]]], now: float, tz: str, title: str) -> bytes | None
def equity_chart(series: dict[str, list[tuple[float, float]]], title: str, tz: str) -> bytes | None
# ctmc/desk.py
@dataclass
class DeskReport:
    parts: list[str]         # Telegram HTML messages in order, each <= 4000 characters
    caption: str             # HTML caption for the chart, <= 1000 characters
    chart: bytes | None
    plain: str               # tag-free preview
    healthy: bool            # meme runner heartbeat fresh (unchanged meaning)
    perps_healthy: bool
    complete: bool           # the separate Jupiter study finished (unchanged meaning)
def build(root: Path, now: float, cfg: dict, *, movers=None, vm=None) -> DeskReport
def deliver(report: DeskReport, client: httpx.Client, env=os.environ) -> None
def deliver_text(text: str, client: httpx.Client, env=os.environ) -> None     # one alert, same owner checks
def fetch_movers(client: httpx.Client, watchlist: dict[str, str]) -> list[dict]
def mover_alerts(movers: list[dict], perps: dict[str, dict], state: dict, now: float,
                 acfg: dict) -> tuple[list[str], dict]                       # pure: alert texts, new state
def trade_alert(kind: str, book: str, item: Position | ClosedTrade) -> str  # "open" | "close"
```

- `fetch_movers`: one GET `https://api.dexscreener.com/tokens/v1/solana/{mint,mint,...}` (at
  most 30 mints per call). For each watchlist symbol keep the pair whose `baseToken.address` is
  that mint and whose `liquidity.usd` is highest; return `{"symbol", "mint", "price", "h1",
  "h24", "liquidity_usd", "url"}` with `h1`/`h24` from `priceChange` in percent. A symbol with
  no pair, or a failed call, yields `None` values (never 0). The meme runner's DexScreener
  budget is separate; this is one call per `alerts.poll_s`.
- `mover_alerts` (pure): a meme alerts when `|h1| >= meme_h1_pct` or `|h24| >= meme_h24_pct`;
  a perps symbol (from `perps_health.market`) when `|chg_1h| >= perps_h1_pct`. Dedupe key
  `symbol:up|down`; a key inside `cooldown_h` of its last alert is skipped; the hour's total is
  capped at `max_per_hour`. `state` is a JSON-able dict kept in `kv` (`alert_state`). Text, for
  example: `🚀 FARTCOIN +10.4% in 1h · $1.23 · 24h +18.0% · not held`.
- `trade_alert`: `🟢 LONG SOL 10x · base · entry 187.42 · stop 184.90 (-$9.80) · liq 170.10`
  and `✅ CLOSED SOL long +$18.40 (+1.9R) · trailing stop · held 2h10m`. HTML-escaped.

- Chart: dark, clean, legible on a phone (portrait, about 1280 x 1600 px). One panel per symbol:
  the last `chart_hours` of `chart_tf` candles, EMA20/EMA50, entries (▲ long / ▼ short) and
  exits (✕, green win / red loss) of the `base` book, dashed lines for open positions' entry and
  stop. Bottom panel: equity of every book over the last 7 days. Pacific time on the axis.
- Message layout, in order, with plenty of space and short lines (tables in `<pre>`, at most
  32 characters wide so a phone does not wrap them):
  1. **Header**: `CTMC Desk · Paper` and the Pacific time.
  2. **📈 Perps**: books table (trades, win rate, net, profit factor); the `base` book's equity,
     today and 7-day P&L, fees and funding; open positions (side, leverage, entry, mark, uPnL,
     stop and its kind, liquidation price); trades closed in the last hour with their exit
     reason; exits by reason; the strongest skipped setup of the hour and why.
  3. **🌐 Market**: per symbol price, 1h and 24h change, trend arrows `1M 1w 1d 4h 1h`,
     funding per 8h, OI change 1h, buyer share; liquidations (or "n/a"); the next high-impact
     event; top headline; Polymarket lines.
  4. **🐸 Memes**: watchlist movers (DexScreener 1h/24h for `report.meme_watchlist`, WIF and
     FARTCOIN), candidates and top skip reasons, paper meme cash and open positions (the old
     check-in lines, compacted).
  5. **🩺 Health** (last): perps engine and meme runner heartbeats, feed status per source,
     VM load, memory, disk and uptime (from `/proc` and the data volume), version
     (`CTMC_VERSION`), restarts in 24h, and "No real orders".
- Every dynamic string is HTML-escaped. Unknown values print as `n/a`. Prices use thousands
  separators (BTC 0 decimals, ETH and SOL 2).
- `deliver`: same owner-only checks as before (owner id numeric and equal to the chat id,
  `getChat` says private and the id matches). Send the chart with `sendPhoto` (multipart,
  caption, `parse_mode=HTML`), then each part with `sendMessage` (`parse_mode=HTML`,
  `disable_web_page_preview`). If the chart fails, still send the text (with "chart
  unavailable"). Every reply must be `ok` and come back from the owner's chat id.
- `checkin.py` keeps its CLI (`--send`, `--startup`) and duplicate suppression, now keyed on
  `(healthy, perps_healthy, complete)`, and adds `--preview DIR` to write `desk.png`,
  `desk.html` and `desk.txt` locally.

### 6.15 engine.py and cli.py

```python
class PerpsEngine:
    def __init__(self, cfg: dict, store: PerpsStore, hub: FeedHub | None = None,
                 news: NewsMonitor | None = None, poly: PolymarketWatch | None = None,
                 clock=time.time, sleep=asyncio.sleep)
    async def run(self) -> None
    # handlers the hub calls
    def on_trade(self, symbol: str, trade: Trade) -> None
    def on_ctx(self, ctx: MarketCtx) -> None
    def on_book(self, book: BookSnapshot) -> None
    def on_liquidation(self, liq: Liquidation) -> None
    def on_bars(self, symbol: str, tf: str, bars: list[Bar]) -> None
    # one decision pass (also used by tests)
    def decide(self, symbol: str, now: float) -> list[Decision]
    def health(self, now: float) -> dict
```

- Start: refuse unless paper mode; restore every book's broker; record the start
  (`kv perps_starts`, last 50); backfill bars (and save the chart timeframe's bars); then run the
  hub, flush (1 s), funding, heartbeat (10 s), equity (5 min), prune (daily), news,
  Polymarket and alerts tasks. Shutdown on SIGINT/SIGTERM leaves positions open and saved.
- Alerts (when `alerts.enabled` and the Telegram owner settings exist): every `alerts.poll_s`
  run `desk.fetch_movers` and `desk.mover_alerts`; trade alerts for `alerts.trade_books` are
  queued as positions open and close. Delivery runs in a worker thread
  (`asyncio.to_thread(desk.deliver_text, ...)`) so it never blocks the loop; a failed send is
  logged and dropped, never retried in a loop. The engine never calls `getUpdates` (the meme
  runner owns the Telegram long-poll).
- Stops are checked on every trade (throttled to 4 checks per second per symbol) and
  liquidation on every mark. Stop moves, time stops and trend flips happen on closed 1m bars,
  exactly as in the backtest.
- Gap replay: before trades resume after a stream gap, the backfilled 1m bars run through
  `check_bar` for every book (worst case), then through the ExitManager.
- Funding: Hyperliquid settles hourly on the hour, Binance every 8 h; the engine applies the
  latest known rate of the trades source at each settlement.
- A decision pass journals one `Decision` per book per setup: `enter` with the plan, or `skip`
  with the deciding reason. A trigger id enters at most once per book (kept in kv).
- Health (`kv perps_health`, every 10 s), consumed by the desk report:

```json
{"ts": 0, "version": "abc1234", "started_at": 0, "paper": true,
 "books": {"base": {"equity": 0, "open": 0, "day_net": 0, "paused": "", "trades": 0}},
 "market": {"BTC": {"price": 0, "chg_1h": 0, "chg_24h": 0, "trends": {"1M": 1, "1w": 1, "1d": 1, "4h": 0, "1h": -1},
                    "funding_8h": 0, "oi_chg_1h": 0, "buy_ratio_1h": 0, "volume_z": 0, "regime": "trend",
                    "liq_1h": {"long_usd": 0, "short_usd": 0}}},
 "feeds": [{"source": "hyperliquid", "kind": "trades", "ok": true, "age_s": 2, "detail": ""}],
 "errors_1h": 0, "loop_lag_ms": 0, "decisions_1h": 0,
 "best_skip_1h": {"symbol": "SOL", "side": "long", "score": 68, "reason": "funding crowded"}}
```

  Any value may be null (unknown). `liq_1h` is null when liquidations are unavailable.
- CLI: `python -m ctmc perps run`, `perps status`, `perps report [--days N]`,
  `perps download --symbols BTC,ETH,SOL --start YYYY-MM-DD --end YYYY-MM-DD --dest DIR`,
  `perps backtest --data DIR --start ... --end ... [--variants a,b] [--out DIR]`,
  `perps compare --mine FILE [--days N]`. One runner per database (`data/perps-runner.sqlite`
  lock, like the meme runner).
- `perps compare` puts the owner's own exported trades next to the books, locally: a CSV whose
  columns are matched case-insensitively with common aliases (open/close time, symbol, side,
  entry, exit, size or notional, leverage, realized PnL, fees). It prints, to the terminal
  only, trades, win rate, average win and loss, profit factor, average hold, losses split into
  stop-outs and liquidations, and P&L by Pacific hour for the owner and for each book. The file
  is never copied into the database or the repository; a path inside the repository is refused
  unless it is under `data/private/` (git-ignored).

---

## 7. Tests

- `tests/test_perps_<module>.py` per module. pytest only, no network (`httpx.MockTransport`,
  injected WebSocket `connect`, injected clocks and sleeps), `tmp_path` for every file, nothing
  written under the repository's `data/`. Deterministic and fast (the whole perps suite in
  seconds).
- Each module tests its edge cases: None inputs, too little history, gaps, DST in the Pacific
  slot study, stop vs liquidation ordering, partial fills, funding signs, restart restore,
  blocked sources, malformed feed rows, HTML escaping and message length limits.

## 8. Deployment

- `requirements.txt` adds `matplotlib`, `tzdata`, `defusedxml`.
- The Dockerfile takes `ARG GIT_SHA` into `ENV CTMC_VERSION`; the workflow passes the commit.
- `deploy/docker-compose.yml` adds a `perps` service (`python -m ctmc perps run`, same data
  volume, `restart: unless-stopped`, SIGINT stop, log limits, a memory ceiling). The hourly
  `checkin` service keeps its command and now sends the desk report.
