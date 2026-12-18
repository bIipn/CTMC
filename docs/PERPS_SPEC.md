# Perps paper desk — design contract

**Revision 2.** Rewritten after an independent review from three angles: the trading method,
backtest honesty, and whether the modules fit together. Its main findings: the first draft's
5-minute stops let fees and slippage eat 30-40% of every R; its breakouts fired many times a
day; an unknown input could help a trade pass; restarts and gaps were never replayed; bars from
two venues were spliced into one series; and the books changed several things at once, so no
result could be traced to one cause.

**Revision 2.1** after a second review (coverage of every earlier finding, and interface
consistency): the stop floor now covers costs (a stop is widened, never skipped for fees); fixed event
windows block entries only; extension is signed and measured in ATR(1h); the volume baseline scores the
15 minutes that end at the decision; restarts, replays and late gap bars are idempotent and worst case;
books are compared on what they took and skipped, not only on shared trigger ids; and settings reject
typos.

BTC, ETH and SOL perpetual futures, long and short, scanned around the clock and traded **on
paper only**. Several books trade the same signals in separate simulated accounts. Each book
differs from `base` in **one** setting, so a difference in results has one cause. A shadow run
follows every setup, taken or not, so the value of every filter can be measured. A backtester
replays history through the same code. An hourly Telegram desk report and instant alerts show
the results.

This file is the contract between the modules. Shapes live in `ctmc/perps/models.py`, settings
and their defaults in `ctmc/perps/config.py`. If this file and those two disagree, the code wins
and this file gets fixed. Both files are frozen during a build phase: a builder who needs a
change reports it instead of making it.

---

## 1. Hard rules (every module)

1. **Paper only.** Nothing signs, sends or holds a real order or a key. No module imports a wallet,
   an exchange private API or an order endpoint. `python -m ctmc perps run` refuses `--live`;
   there is no live mode.
2. **Unknown is not zero, and unknown never helps.** A missing input is `None` (`{}` for a dict
   field). It never counts as confirmation. A score component whose input is unknown scores its
   minimum; a penalty whose input is unknown applies in full; a guard whose input is unknown falls
   back to a conservative rule or blocks. A report prints `n/a`, never `0`.
3. **Fail closed on entries, keep managing exits, replay every gap.** Stale, missing or incomplete
   data blocks new entries. Open positions keep their stops. Every stretch the engine did not see
   (a stream gap, a crash, a deploy, a reboot) is replayed bar by bar, worst case, before newer
   prices are used (6.14, 6.21).
4. **No look-ahead, no stale decisions.** A decision at time t uses only bars closed at or before
   t, and OI, funding and events known at or before t. An entry fills at the next price after the
   decision: the first trade live, the next 1m open in a backtest. A decision made more than
   `decision_max_delay_s` after its bar closed never opens a position, and bars replayed after a
   restart only manage exits.
5. **One bar venue.** Every bar of a run comes from one venue: seeded, backfilled and built from
   live trades. OI, funding, mark and book come from that venue too. Two venues are never spliced
   into one series (6.14).
6. **Network only where named:** `ctmc/perps/feeds/*`, `ctmc/perps/news.py`,
   `ctmc/perps/polymarket.py`, `ctmc/perps/history.py` (downloads), `ctmc/alerts.py` (DexScreener
   and Telegram) and `ctmc/desk.py` (Telegram). Every other module is pure, plus SQLite in
   `store.py`.
7. **Public repository.** No owner wallet address, transaction signature, per-trade row of the
   owner, dated balance or personal trading record in code, tests, fixtures or docs. Recorded venue
   payloads live only in `tests/fixtures/*.json`, trimmed to the fields the parser reads, with every
   address or hash replaced by a placeholder that is neither hex nor base58 (`USER_A`, `HASH_1`).
   Parsers ignore and never store users, hashes and trade ids. Perps adds nothing to
   `tests/fixtures/public_addresses.txt`.
8. **Small machine.** The Azure VM is a B1s: 1 burstable vCPU (10% baseline), 1 GiB RAM plus 1 GiB
   swap. The engine stays under about 150 MB RSS and a few percent CPU: bounded deques, indicators
   over fixed windows computed once per bar close and shared by every book, no pandas. Backtests
   stream their data and run off the VM unless forced.
9. **Determinism.** The same inputs give the same outputs. Clocks are injected (`clock=time.time`),
   never read inside pure code. Indicators use fixed windows (6.2), so a value never depends on how
   much history the caller holds. Ties break by fixed rules. Random resampling uses a fixed seed.
10. **Times** are epoch seconds UTC. "Today", daily limits, hour windows, the night book and the
    time-of-day studies use the configured `timezone` (`America/Los_Angeles`) through `zoneinfo`,
    never a fixed offset. DST days have 23 or 25 hours and the code handles both.
11. **Honest statistics.** A book's result is its expectancy per position, in R, after costs, with
    its uncertainty. No book is called better than another while the samples are below the
    thresholds of section 7.

---

## 2. Package layout, owners and build order

```
ctmc/perps/
  __init__.py      package doc
  models.py        shared dataclasses and code lists                (foundation, frozen)
  config.py        defaults, books, validation                      (foundation, frozen)
  bars.py          bar series, multi-timeframe store, derivation, gaps, clock skew
  indicators.py    pure indicators over fixed windows; VolumeBaseline
  regime.py        trend / range / chop, failed breakouts, price shock
  levels.py        price levels: unmitigated pivots, prior day and week, opens, Asia range, Donchian
  events.py        economic calendar: classification, windows, static file, fixed-window fallback
  features.py      InputState, snapshot_inputs, build_snapshot, exit_inputs, htf_bias, readiness
  signals.py       Strategy.evaluate(), passes_variant()
  risk.py          liquidation price, plan_trade(), RiskGate
  exits.py         ExitManager (returns actions, never changes a position)
  paper.py         PerpsPaperBroker: isolated margin, fills, funding, liquidation (owns positions)
  book.py          Book, ShadowBook, decide_all(): the per-book pipeline the engine and the
                   backtester both drive
  store.py         PerpsStore: SQLite persistence (data/perps.sqlite)
  stats.py         statistics, bootstrap intervals, filter attribution, book comparison
  feeds/
    __init__.py    re-exports
    base.py        Source protocol, Connect, errors, HTTP classification, helpers (foundation, frozen)
    hyperliquid.py binance.py bybit.py okx.py
    hub.py         FeedHub, FeedSink: venue choice, streams, polls, gap backfill
  news.py          macro calendar + RSS headlines (data/perps-intel.sqlite)
  polymarket.py    prediction-market odds (data/perps-intel.sqlite)
  history.py       data.binance.vision downloader and readers
  backtest.py      load_data, Backtester, parity replay, write_report
  charts.py        matplotlib PNG renders (Agg, lazy import, never pyplot)
  engine.py        PerpsEngine: the 24/7 loop
  cli.py           `python -m ctmc perps run|status|report|download|backtest|parity|compare`
  data/us_events.csv   static US release calendar (optional; built from official schedules)
ctmc/alerts.py     DexScreener movers, mover and trade alerts, deliver_text (no matplotlib, no meme imports)
ctmc/env.py        _load_dotenv (moved from ctmc/__main__.py, which re-exports it)
ctmc/desk.py       the hourly Telegram desk report (perps + market + memes + health)
ctmc/checkin.py    CLI that builds and sends the desk report (keeps its name for compose)
```

**Build phases.** Phase 0: `models.py`, `config.py` and `feeds/base.py` match this revision and are frozen.
Phase 1, in parallel: bars, indicators, levels, regime, events, risk, exits, paper, store, stats,
feeds, news, polymarket, history (amend), charts (built). Phase 2: features, signals, book.
Phase 3: backtest; alerts with desk and checkin (one owner). Phase 4 (integration owner): engine,
cli, `ctmc/env.py`, the `perps` dispatch in `ctmc/__main__.py`, `config.yaml`, README,
`docs/PERPS.md` and the compose `perps` service.

**Import hygiene.** Inside `ctmc/perps` use absolute `ctmc.perps...` imports and never import the
meme stack (`ctmc.models`, `ctmc.report`, `ctmc.storage`, ...). `ctmc/desk.py` aliases meme types
(`from ctmc import models as meme_models`) because `ctmc.perps.models.Position` and
`ctmc.models.Position` differ. `ctmc/desk.py` never imports `engine` or `checkin` and loads
matplotlib only through `charts`' lazy import. There is no shared `tests/conftest.py`: every test
file stands alone.

---

## 3. Shapes (summary of models.py)

- `Bar(t, o, h, l, c, v, buy_v=None, n=None, closed=True, src="")`: `t` is the open time aligned to
  the timeframe; `buy_v` is taker-buy base volume or `None`; `src` is the venue (`""` = unknown).
- `Trade(ts, px, sz, side, source)`: `side` is the **taker** side (`"long"` = the taker bought);
  `ts` is the venue's time.
- `MarketCtx`: mark, index, mid, `funding_rate` per `funding_interval_h` (the rate accruing now),
  open interest (base), day volume. Property `funding_8h`.
- `BookSnapshot(bids, asks)`: best first, `(px, sz)`. Properties `mid`, `spread_frac`.
- `Liquidation(side, px, sz)`: `side` is the side of the **liquidated position**.
- `FeedStatus(source, kind, ok, last_ts, detail)`.
- `TrendState(tf, direction, strength, note)`: direction +1 / -1 / 0, strength 0..1. Property
  `known` is False when `note == INSUFFICIENT` ("insufficient history"); unknown is never "flat".
- `Snapshot`: section 6.6.
- `Setup`: a triggered candidate. `entry`, `stop` and `atr` may be `None` (then a blocker says why).
  `stops` holds the stop per basis (`"15m"`, `"5m"`), `room_r` the room per basis, `level` the price
  that was broken, reclaimed or held, `blockers` maps a code to a plain sentence.
- `Plan`: the sized order (risk.plan_trade), including `cost_usd`, `cost_r`, the loss `cap`, the
  `basis` and whether the entry is a `maker` fill.
- `Reject(code, reason)`: why something was refused: a stable code from `SKIP_CODES` for reports and
  a plain sentence for people. `passes_variant`, `plan_trade`, `RiskGate.allow` and
  `PerpsPaperBroker.open` return one instead of raising.
- `PendingOrder`: an entry or close waiting for the next price, or a resting retest limit. `venue` is
  the bar venue at the decision (entries).
- `Position`: an open position. `qty0`, `high_water` and `low_water` default to `None` and are
  filled from `qty` and `entry` in `__post_init__`, so a row saved by an older version restores
  correctly. `partial_px` and `partial_pct` carry the partial target; `venue` the bar venue at the
  fill. `funding_ts` is the time of the last funding settlement applied and `checked_t` the open time
  of the last 1m bar `check_bar` processed, so a replay after a crash never pays funding twice or
  re-checks a bar against a stop that moved after it. Property `riding` is True when the stop sits at
  or beyond entry (long: `stop >= entry`). A position is **proven** when `trail_active` or
  `breakeven_done` is set (6.9).
- `ClosedTrade`: one closed piece. `piece` is 1, 2, ... for the pieces of a position in order, and
  0 for a combined row that covers the whole position. Property `outcome` is `win`, `loss` or
  `scratch` (`|r_multiple| <= 0.05`).
- `Decision`: one journal line per book per setup: `action` enter or skip, `code` (a `SKIP_CODES`
  value for a skip, `""` for an enter), `reason`, `plan`, `components`, `blockers`, `features`.
- `Action`: `move_stop`, `close` or `flag` (`flag` records a state change: `stop_breakeven` or
  `trend_flip`).
- `ExitInputs`: what the exit manager reads from closed bars (6.6).
- `ShadowOutcome`: the result of one shadow trade with every book's verdict on its setup.
- Code lists: `SIDES` (long, short), `SYMBOLS` (BTC, ETH, SOL), `TIMEFRAMES`, `TF_SECONDS` (fixed
  lengths only: no `1M`; use `bars.tf_end` for month ends), `SETUP_KINDS` (breakout, pullback,
  reclaim, donchian), `SAFETY_BLOCKERS`, `FILTER_BLOCKERS`, `SKIP_CODES`, `STOP_BASES` (15m, 5m),
  `REGIMES`, `ENTRY_MODES` (market, retest), `EVENT_KINDS`, `EXIT_REASONS` (`stop_initial,
  stop_breakeven, stop_trail, take_profit, partial, time, trend_flip, event, liquidation, manual,
  risk_off, end_of_data`), `STOP_REASONS` (the `stop_reason` values: stop_initial, stop_breakeven,
  stop_trail, trend_flip) and `SCRATCH_R = 0.05`.

Water marks: `high_water` is the **best** price since the fill (long: highest, short: lowest),
`low_water` the **worst**. `stop_reason` is the code a stop hit would carry now (it starts
`stop_initial` and becomes `stop_breakeven`, `stop_trail` or `trend_flip` as the stop moves).

---

## 4. Settings and books

`perps_config(cfg)` reads `cfg["perps"]` (a missing section means all defaults), lays it over
`PERPS_DEFAULTS` and validates. `perps_section_config(section)` does the same for a bare section
(tests and backtests). `variant_config(pcfg, name)` returns `{"name", "risk", "strategy",
"exits"}`: the base sections with that book's overrides. A book set to `false` in config.yaml is
removed. A book may override any `risk` or `exits` key, but only the **pass-level** strategy keys
in `PASS_KEYS` (`min_score, kinds, require_confirm, min_volume_z, hours_pt, ignore_blockers,
entry_mode, retest_minutes, stop_basis`), because the signal is computed once for all books.
Validation rejects any other strategy key in a book with a message such as
"perps variants.x.strategy.bias_min changes the shared signal: set it in the base strategy".

Validation also rejects:
- any setting name that `PERPS_DEFAULTS` does not have at the same path ("perps setting
  strategy.min_scor is unknown"), except inside maps keyed by data (`config.FREE_MAPS`: timeframes,
  symbols, kinds, watchlist coins, Polymarket groups), whose keys are checked where a fixed list exists;
- a book name that is not in `PERPS_DEFAULTS["variants"]`: the book list is registered in advance
  (section 7), so a typo cannot add a sixteenth book cloned from base;
- fractional counts and minutes (`max_open_positions`, `losing_streak_pause`, `retest_minutes`,
  `breakout_lookback`, `cooldown_after_loss_min`, `event_exit_min`, `max_per_hour`, `max_items`,
  `keep_per_group`, the volume-baseline sample counts, `warmup_days`, `retention_days`);
- poll intervals under 30 s (news, Polymarket, alerts) and non-https feed URLs;
- `grace_s >= decision_max_delay_s` (every decision would arrive too late);
- a book with 5m stops whose `min_stop_pct` is below `config.cost_floor(costs, max_cost_share)`
  (every setup would fail the cost check), and any book whose cost floor exceeds 5%.

`perps: false` in config.yaml means `{"enabled": false}`; `perps: true` or an empty section means the
defaults; any other non-mapping is an error. With `enabled: false`, `perps run` exits 0 with "perps
disabled in config.yaml" and the desk prints "Perps disabled".

Portfolio limits are the same numbers in every book (`cluster_risk_usd` 30: two full-risk trades in one
direction; `daily_loss_usd` 45), so a book that changes its loss cap changes only that.

`base` is the owner's method made explicit (6.7): 15m-structure stops with a noise floor that also
covers costs (a stop too tight for the fees is widened, never skipped for them); trend, regime,
15m-structure and daily gates; level breakouts, pullbacks and sweep-and-reclaim entries; kind-aware
confirmation, scored; score >= 60; $100 margin with the leverage fitted from 20x / 10x / 5x to a $15
planned-loss cap; breakeven after +1.5R once a 15m higher low has formed; a 3 x ATR(15m) chandelier
trail; positions still at risk close after 4 hours, proven positions (an active trail or a real
breakeven) may run 12 hours; stops pulled to breakeven before high-impact releases from a real
calendar.

**Leverage bands at the default costs.** `config.cost_frac` is 0.17% of notional, so the cost floor
for 15m stops is a 0.54% stop. With $100 margin, the planned loss is about `100 x L x (stop % + 0.15%)`:
20x fits stops of 0.54-0.60%, 10x 0.60-1.35%, 5x 1.35-2.85%; a wider stop is skipped (`loss_cap`).
Dollar P&L therefore depends on the rung a trade lands on, so books are judged in R and dollars are
printed beside R.

| book | differs from base in exactly one way |
|---|---|
| `loose` | the entry filters off: no regime, 15m-structure or daily gate, score >= 55, and the first draft's 1-hour Donchian breakout also trades |
| `score70` | score >= 70 |
| `score80` | score >= 80 |
| `confirm` | taker flow and participation must confirm (each kind's own test) |
| `stop5m` | the first draft's 5m-structure stops, fees allowed up to 45% of the risk |
| `retest` | breakouts enter on a retest of the level with a maker limit, valid 30 minutes |
| `no_be` | the stop never moves to breakeven |
| `quick` | proven positions also close after 4 hours (what the earlier evidence favoured) |
| `ride` | proven positions may run 48 hours |
| `fixed10` | always 10x; the setup is skipped when the planned loss is over the cap |
| `conviction` | the loss cap follows the score: 60+ $10, 72+ $15, 84+ $25 |
| `scale` | takes 50% off at the target level with a maker limit (at 2R, `partial_fallback_r`, when there is no target); breakeven only after that fills |
| `flat_events` | flattens before high-impact releases from a real calendar instead of protecting |
| `night` | enters only 00:00-04:00 Pacific (the owner's old hours) |

The **shadow run** is not a book: it follows every setup that has a stop (blocked or not, every
kind, one shadow trade per trigger id) with base exits and no portfolio limits, and records each book's
verdict on it, including the risk plan's refusals such as `cost` and `loss_cap` (6.11). It answers
"does this filter remove more winners or more losers?".

**Instant alerts** (`alerts`): between hourly reports the engine sends a short Telegram message when
a coin on `report.meme_watchlist` moves at least `meme_h1_pct` in an hour or `meme_h24_pct` in a
day, when BTC, ETH or SOL moves at least `perps_h1_pct` in an hour, and when a book listed in
`trade_books` opens or closes a position. Each coin and direction alerts at most once per
`cooldown_h`, and at most `max_per_hour` alerts go out in an hour. A move is reported whether or not
anything was bought: the owner missed a +10% FARTCOIN hour because only buys were announced.

---

## 5. Timeframes and readiness

`1m 5m 10m 15m 30m 1h 4h 1d 1w 1M`. Fixed lengths in `TF_SECONDS`. `1w` bars start Monday 00:00 UTC,
`1M` bars on the first of the month 00:00 UTC. Decisions are made when a `decision_tf` (default
`5m`) bar closes. `1M` is shown in reports but is not in the default `trend_weights` (55 monthly
closes do not exist on every venue). `1w` trends use EMA 10/20 (`strategy.trend_ema`).

**Readiness.** Indicators need fixed amounts of closed history (6.2). Until a symbol meets every
requirement below, its entries are blocked with a reason such as "not ready: 4h trend 120/255
bars", live and in the backtest alike. Health, the desk and backtest `meta` list what is missing.

| input | needs |
|---|---|
| 24h VWAP | at least 1430 closed 1m bars inside the last 1440 minutes |
| taker flow | 60 closed 1m bars with `buy_v` known |
| trend state with EMA 20/50 (5m, 15m, 1h, 4h, 1d) | 5 x 50 + 5 = 255 closed bars |
| trend state 1w (EMA 10/20, strength from ATR(10)) | 105 closed weekly bars |
| ATR(14) | 141 closed bars of that timeframe |
| ADX(14) on 1h | 155 closed 1h bars |
| room check | 200 closed 1h bars and 100 closed 4h bars |
| volume_z | 5 earlier samples of the same 5-minute slot and day type |
| prior day / prior week levels | 1 closed 1d / 1w bar |

The only gap block is 6.6 rule 5 (an unfilled 1m gap in the last 60 minutes); readiness never holds
a symbol for a day because of one missing minute.

Live, every timeframe is seeded from the bar venue's REST candles (6.14), so a start is ready in
minutes. In a backtest every timeframe is seeded from that timeframe's own history files (6.18).
`1w` and `1M` are always built by `BarStore.seed(symbol, "1d", ...)` and the 1d accumulators, live and
in the backtest; nobody seeds `1w` or `1M` directly.

---

## 6. Module contracts

### 6.1 bars.py

```python
def align(ts: float, tf: str) -> int
def tf_end(t: int, tf: str) -> int                  # open time of the next bar
def resample(bars: Sequence[Bar], tf: str) -> list[Bar]
class BarSeries:                                     # one symbol, one timeframe
    def __init__(self, tf: str, maxlen: int)
    closed: deque[Bar]                               # closed bars, oldest first, strictly increasing t
    current: Bar | None                              # the bar still forming (closed=False)
    def add(self, bar: Bar) -> bool                  # append a closed bar; False (and counted) if not newer
    def last(self, n: int) -> list[Bar]
class BarStore:                                      # all symbols, all timeframes, ONE venue
    def __init__(self, symbols, venue: str = "", maxlen: dict[str, int] | None = None)
    venue: str
    late_trades: int; late_bars: int; foreign: int   # counters for health
    def series(self, symbol: str, tf: str) -> BarSeries
    def closed(self, symbol: str, tf: str, n: int | None = None) -> list[Bar]
    def on_trade(self, symbol: str, trade: Trade, recv_ts: float | None = None) -> dict[str, list[Bar]]
    def on_bar_1m(self, symbol: str, bar: Bar) -> dict[str, list[Bar]]
    def flush(self, symbol: str, now: float, grace_s: float = 2.0) -> dict[str, list[Bar]]
    def seed(self, symbol: str, tf: str, bars: Sequence[Bar], until: int) -> int   # bars accepted
    def gaps(self, symbol: str, since: float) -> list[tuple[int, int]]           # unfilled 1m periods [start, end)
    def clear_gap(self, symbol: str, start: int, end: int) -> None               # the venue confirmed no trades
    def skew(self, symbol: str) -> float | None                                  # median(recv_ts - trade.ts), last minute
    def last_price(self, symbol: str) -> float | None
    def last_1m(self, symbol: str) -> int | None                                 # t of the last closed 1m bar
```

The `dict[str, list[Bar]]` results map each timeframe to the bars that closed in that call.

- **Derivation**: `1m -> 5m, 10m, 15m, 30m, 1h, 4h, 1d` and `1d -> 1w, 1M`. A derived bar's `o` is its
  first child's open, `h`/`l` the extremes, `c` the last child's close, `v` the sum, `buy_v` the sum
  (None if any child's is None), `n` the sum (None if any is None), `src` the store's venue. A
  derived bar closes when the child that completes its period closes, or when a child of a later
  period arrives.
- **A partial first period is dropped, never closed**: the first period each accumulator sees (since
  the store was created) is dropped when its first child is not the period's first child, so a partial
  first 4h or 1d bar never enters history. The 1w and 1M accumulators started by `seed("1d")` follow
  the same rule with the first seeded day. After that, a period closes with the children that arrived;
  minutes missing inside it are recorded gaps or venue-confirmed empty minutes.
- **No invented bars.** `on_trade` builds the forming 1m bar (`buy_v` sums taker-buy sizes and is a
  known 0 when there were no buys). A trade older than the forming bar's open is ignored and counted
  in `late_trades`. 1m bars stay strictly increasing:
  - `on_bar_1m(bar)` with `bar.t` equal to the forming bar's open **replaces** the forming bar and
    closes it (the venue's complete bar wins over our partial one); with `bar.t` later than the
    forming bar, the forming bar closes first; with `bar.t` at or before the last closed 1m bar, the bar
    is ignored and counted in `late_bars`.
  - When a trade or a 1m bar arrives one or more whole minutes after the last closed 1m bar ended, the
    missing minutes are recorded as a **gap**; nothing is filled in. The FeedHub backfills from the same
    venue's REST before it releases newer trades (6.14), so a backfilled bar is always newer than the last
    closed one. `clear_gap` removes minutes the venue's REST covered without a bar (no trades at all);
    no bar is created for them. A flat zero-volume bar exists only when the venue's REST returned one.
  - Gaps older than 2 days are forgotten (bounded memory).
- `flush(now)` closes the forming 1m bar once `now - (skew or 0) >= tf_end + grace_s`, so 5m
  decisions happen on time even when no trade lands right at the boundary, and a VM clock that runs
  ahead of the venue does not drop trades as late. The engine flushes a symbol only while the hub
  reports its trade stream connected; during an outage the forming bar waits for the backfill.
- **Seeding and the seam**: `seed(symbol, tf, bars, until)` accepts closed bars with `t == align(t, tf)`
  and `tf_end(t, tf) <= until` (never `t + TF_SECONDS[tf]`, which has no `1M`), strictly increasing, no
  duplicates. `until` is the **seam**: the open of the first 1m bar that will be fed through
  `on_bar_1m`, and it is always 00:00 UTC, so every intraday period after it is built whole from 1m
  bars and no period straddles the seam. `seed(symbol, "1d", ...)` also builds and closes every whole
  1w and 1M period from the seeded days and primes the period in progress, so the week and month in
  progress at the seam include the seeded days (the first seeded week or month, if it starts
  mid-period, is dropped like any partial first period). Callers never seed `1w` or `1M`; `seed`
  rejects them. The symbol's seam is the largest `until` seeded; a trade or 1m bar older than it is
  ignored and counted in `late_trades` / `late_bars`, as is a later `on_bar_1m` for a period already
  closed.
- The seam is the same live and in a backtest: live, 00:00 UTC yesterday (earlier when the downtime
  replay needs it, 6.21); in a backtest, 00:00 UTC one day before the first replayed day. The 1m bars from
  the seam onward go through `on_bar_1m` in order before any decision.
- **One venue**: a bar whose `src` is set and differs from `venue`, or a trade whose `source`
  differs, is rejected and counted in `foreign`.
- Default `maxlen`: 1m 1500, 5m 2000, 10m 1000, 15m 3000, 30m 1000, 1h 1000, 4h 600, 1d 800, 1w 300,
  1M 120.
- Invariants (test them): feeding a 1m history through `on_bar_1m` gives the same closed bars per
  timeframe as `resample` of that history; seeding plus feeding gives the same bars as feeding
  everything.

### 6.2 indicators.py (pure, fixed windows, None when there is too little data)

```python
def ema(values: Sequence[float], period: int) -> list[float | None]   # see "fixed windows"
def ema_last(values: Sequence[float], period: int) -> float | None
def true_ranges(bars) -> list[float]
def atr(bars, period: int = 14) -> float | None
def adx(bars, period: int = 14) -> float | None
def vwap(bars) -> float | None                                         # typical price (h+l+c)/3, volume weighted
def rolling_vwap(bars_1m, n: int = 1440, tolerance: int = 10) -> float | None   # bars inside the last n minutes
def session_vwap(bars_1m, now: float, min_minutes: int = 240) -> float | None   # display only
def swing_points(bars, left: int = 2, right: int = 2) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]
def trend_state(bars, tf: str, fast: int = 20, slow: int = 50) -> TrendState
def structure(bars, fast: int = 20, slow: int = 50) -> int | None    # +1 / -1 / 0, None when short
def buy_ratio(bars) -> float | None                                    # sum(buy_v)/sum(v); None if any buy_v None or volume 0
def cvd_slope(bars) -> float | None                                    # least-squares slope of cumulative (2*buy_v - v), / mean volume
def cvd_divergence(bars, side: str, n: int = 12) -> bool | None
def wick_profile(bar) -> dict                                          # {"upper", "lower", "body"} fractions of the range (0 when range 0)
def book_imbalance(book, within: float = 0.005) -> float | None       # (B-A)/(B+A) of sizes within +-0.5% of mid
def efficiency_ratio(closes, n: int) -> float | None                  # |c[-1]-c[-n-1]| / sum |diff|
def donchian(bars, n: int) -> tuple[float, float] | None
def rolling_volume(bars_5m) -> tuple[int, float] | None              # (end, volume) of the last three closed 5m bars
class VolumeBaseline:
    def __init__(self, tz: str, weekday_samples: int = 10, weekend_samples: int = 8, min_samples: int = 5)
    def add(self, end_ts: float, volume: float) -> None   # once per closed 5m bar, in time order
    def z(self, end_ts: float, volume: float) -> float | None
    def samples(self, end_ts: float) -> int
```

`VolumeBaseline(tz, **settings)` takes `pcfg["volume_baseline"]` without its `tz` key; `tz` is
`volume_baseline.tz`, or `pcfg["timezone"]` when that is None.

- **Fixed windows** (so live, backtest and post-restart values agree): `ema(p)` uses exactly the last
  `5p` values, seeded with the SMA of the first `p` of them (earlier positions None); with fewer than
  `5p` values every position is None. `true_ranges(bars)` has `len(bars) - 1` values (each uses the
  previous close). `atr(n)` is Wilder's RMA over exactly the last `10n` true ranges (needs `10n + 1`
  bars), seeded with the mean of the first `n`. `adx(n)` uses exactly the last `11n + 1` bars.
  `trend_state` needs `5 * slow + 5` closed bars. Fewer bars means "insufficient history".
- `trend_state`: direction +1 when `close > ema_fast > ema_slow` and `ema_fast` rose over the last 5
  bars; -1 for the mirror; else 0. Strength = `clamp(|ema_fast - ema_slow| / (2 * ATR(k)), 0, 1)` with
  `k = min(14, slow // 2)` when direction != 0, else 0. So EMA 20/50 uses ATR(14) (141 bars, inside the
  255 needed) and the weekly EMA 10/20 uses ATR(10) (101 bars, inside the 105 needed): live seeding (800
  daily bars) and a backtest give the same weekly state. Too little data: `TrendState(tf, 0, 0.0,
  INSUFFICIENT)`.
- `rolling_vwap(bars_1m, n, tolerance)`: the VWAP of the closed 1m bars whose open time lies in the n
  minutes ending with the last bar's close; None when fewer than `n - tolerance` such bars exist (a few
  venue-empty minutes never make the 24h VWAP unknown).
- `efficiency_ratio` is 0.0 when the price did not move at all (sum of |diff| is 0); None only with too
  few closes.
- `structure`: +1 when `EMA_fast > EMA_slow` and `EMA_slow` rose over the last 5 bars, -1 for the
  mirror, 0 otherwise. It ignores where the last close sits, so a healthy pullback below EMA20 keeps
  its structure.
- `swing_points`: a pivot high at i has `h[i]` strictly above the `left` bars before and the `right`
  bars after; the last `right` bars can never be pivots (they are not confirmed yet). Indexes refer
  to the input list.
- `cvd_divergence(long)`: over the last `n` bars, price made a lower low than the earlier low in that
  window while cumulative delta made a higher low; mirror for short. None if any `buy_v` is unknown.
- `rolling_volume(bars_5m)`: the summed volume of the last three closed 5m bars and their end (`t + 300`
  of the last); None unless the three are consecutive (`t`, `t - 300`, `t - 600`). This is the volume of
  the 15 minutes that end at the decision, so `volume_z` never scores volume from before the trigger.
- `VolumeBaseline`: a sample is one rolling 15-minute volume, keyed by its end. The slot is the end's
  local time of day in `tz` (zoneinfo), a multiple of 5 minutes (288 slots); the day type is weekend
  when the local date of `end_ts - 1 s` is a Saturday or Sunday, else weekday. It keeps, per (day type,
  slot), a deque of the last `weekday_samples` / `weekend_samples` volumes. On the fall-back DST day the
  repeated hour keeps only its first occurrence (fold 0); a slot that does not exist on the
  spring-forward day is simply missing. `z(end_ts, volume)` compares the volume with the earlier
  samples of its own slot and day type (never itself): robust z = `(v - median) / (1.4826 * MAD)`; when
  MAD is 0, mean and standard deviation; when that is 0 too, or there are fewer than `min_samples`, None.
  Callers add one sample per closed 5m bar (`rolling_volume` of the last three), live and in a backtest,
  starting with the seeded 5m bars (6.14, 6.18).
- Callers pass bounded tails; each function takes the window it needs from the end.

### 6.3 regime.py

```python
def classify(bars_15m, bars_1h, rcfg: dict) -> str     # "trend" | "range" | "chop" | "unknown"
def recent_failed_breakout(bars, side: str, lookback: int = 24, n: int = 12, within: int = 2) -> bool | None
def price_shock(bars_1m, atr_15m: float | None, mult: float = 2.0, n: int = 5) -> bool | None
```

`rcfg` is `pcfg["regime"]`.

- `chop`: efficiency ratio of the last 20 15m closes < `chop_er` (0.15) and the mean of `upper +
  lower` wick fractions over the last 12 15m bars > `chop_wick` (0.55).
- `trend`: ADX(14) on 1h >= `trend_adx` (22) and the 15m efficiency ratio >= `trend_er` (0.30).
- `range`: ADX(14) on 1h < `range_adx` (18), and not chop.
- otherwise, or with too little data: `unknown`.
- `recent_failed_breakout(long)`: within the last `lookback` bars, a bar i closed above the high of
  the `n` bars before it and one of the next `within` bars closed back below that high. Only bars with
  `i + within <= last index` count (the follow-through is already known). None with too little data.
  Mirror for short.
- `price_shock`: `|close[-1] - close[-1-n]| >= mult * atr_15m` over the last `n` closed 1m bars. None
  when ATR or the bars are missing. It stands in for the liquidation-cascade guard when no
  liquidation feed is reachable (a US VM may reach none of them).

### 6.4 levels.py (pure)

```python
@dataclass(frozen=True)
class Level:
    px: float
    kind: str        # donchian | prior_day_high | prior_day_low | asia_high | asia_low | pivot_1h | pivot_4h
                     # | prior_week_high | prior_week_low | week_open | month_open | swing_15m_low | swing_15m_high
                     # | recent_high | recent_low
def unmitigated_pivots(bars, left: int = 3, right: int = 3, side: str = "high") -> list[float]
def prior_day(bars_1d, now: float) -> tuple[float, float] | None       # (high, low) of the last closed UTC day
def prior_week(bars_1w, now: float) -> tuple[float, float] | None
def period_open(bars_1d, now: float, tf: str) -> float | None           # first 1d open of the current week ("1w") or month ("1M")
def asia_range(bars_15m, now: float) -> tuple[float, float] | None     # 00:00-08:00 UTC today, only after 08:00 UTC
def breakout_levels(bars: BarStore, symbol: str, now: float, side: str, scfg: dict,
                    decision_tf: str = "5m") -> list[Level]
def target_levels(bars: BarStore, symbol: str, now: float, side: str) -> list[Level] | None   # None = not enough history
def round_tick(px: float, symbol: str, scfg: dict) -> float
```

- `unmitigated_pivots`: pivots (6.2 rule) not exceeded by any later close (a high a later close went
  above is no longer resistance).
- `breakout_levels(long)`: the high of the last `breakout_lookback_h` hours of decision bars
  (Donchian), the prior UTC day's high, today's Asia high (after 08:00 UTC), and unmitigated 1h pivot
  highs (3/3) from the last 200 1h bars. Mirror for short.
- `target_levels(long)`: unmitigated 1h pivots (last 200 1h bars) and 4h pivots (last 100 4h bars),
  the prior day and week highs, the week and month opens, and the recent extremes (`recent_high`): the
  highest high of the last 24 closed 1h bars and the highest high of the closed 15m bars since 00:00
  UTC (none in the first 15 minutes of the day). The recent extremes keep the room check honest when
  the nearest resistance is simply yesterday's or this morning's top rather than a pivot. None when
  fewer than 200 closed 1h or 100 closed 4h bars exist. Mirror for short (`recent_low`).
- `round_tick` rounds to `strategy.tick[symbol]` (BTC 1.0, ETH 0.1, SOL 0.01), for trigger ids.

### 6.5 events.py (pure plus one file read)

```python
def classify(title: str) -> str                      # one of models.EVENT_KINDS
def load_calendar(path: Path) -> list[dict]          # [{"ts", "kind", "title"}], [] when the file is missing
class EventCalendar:
    def __init__(self, ecfg: dict, tz: str = "America/New_York", static: list[dict] | None = None)
    def state(self, now: float, live: list[dict] | None) -> dict     # Snapshot.events, never {}
    def window(self, kind: str) -> tuple[float, float]               # minutes before, after
```

`ecfg` is `pcfg["events"]`.

- `classify`: FOMC (rate decision, statement, press conference, "Federal Funds"), CPI (core CPI
  too), NFP (non-farm payrolls, employment situation), PCE, PPI, else other. Case-insensitive.
- Windows per kind (`events.windows_min`): FOMC [30, 90] (the press conference starts 30 minutes after
  the statement), CPI / NFP / PCE [30, 30], PPI and other [15, 15].
- `state(now, live)`: `live` is `NewsMonitor.upcoming(now)` (6.15): a list when the Forex Factory
  calendar is fresh (possibly empty), None when it was never fetched, is stale or could not be read.
  Source order: a list -> `forexfactory` (an empty list means fresh with nothing in range: no blackout,
  `next_*` None); None -> the static file when its span covers `now` (`file`); else the **fixed US
  data windows** `events.fixed_windows_et` (weekdays 08:25-08:50 and 13:55-14:45 America/New_York,
  `fixed_windows`). It returns `{"blackout": bool, "next_title", "next_ts", "minutes_to_next", "kind",
  "source": "forexfactory" | "file" | "fixed_windows"}`; `next_ts` is the start of the next window (an
  event's time minus its "before" minutes), `minutes_to_next` is 0 inside a window. With fixed
  windows, `blackout` is True inside a window and `next_*` describe the next window. Missing calendar
  data therefore blocks the busiest minutes instead of trading through them (rule 2).
- **Only a real calendar moves open positions.** Fixed windows block new entries only: with source
  `fixed_windows` (or the fail-closed `none`, 6.6) `exit_inputs` reports no event and the Book's
  `in_event` is False, so the event policy, the event slippage multiplier and the `flat_events` book
  act only on `forexfactory` or `file` events. A guessed window never closes or tightens a position.
- `ctmc/perps/data/us_events.csv` (columns `ts_utc,kind,title`, ISO UTC times) is built later from the
  official schedules (federalreserve.gov, bls.gov, bea.gov). It is public schedule data. Until it
  exists, backtests use fixed windows for entries and run without event exits, and the report header
  says "events: fixed windows (entries only), event exits off: no calendar"; results about the event
  policy (the `flat_events` book) do not count until the file exists (section 7).

### 6.6 features.py — inputs, the Snapshot, exit inputs

```python
@dataclass
class InputState:                         # live: fed by the engine; backtest: fed from history
    venue: str
    last_trade_ts: dict[str, float]
    ctx: dict[str, deque]                 # symbol -> deque[MarketCtx], last 2 h, one per poll
    settled: dict[str, tuple[float, float, float]]   # symbol -> (ts, rate, interval_h) of the last settlement
    book: dict[str, BookSnapshot]
    liq: dict                             # (source, symbol, side) -> deque of (bucket_t, usd), 5-min buckets, 6 h
    liq_since: dict[str, float]           # source -> connected since
    events: dict | None
    news: dict[str, dict] | None          # symbol -> NewsMonitor.features()
    polymarket: dict | None
    stale_extra: set[str]                 # e.g. "venue_switch"
def snapshot_inputs(state: InputState, symbol: str, now: float, pcfg: dict) -> dict   # keyword args for build_snapshot
def build_snapshot(symbol: str, now: float, bars: BarStore, pcfg: dict, baseline: VolumeBaseline | None, *,
                   ctx: MarketCtx | None = None, oi_1h_ago: float | None = None,
                   funding_settled: tuple[float, float, float] | None = None,
                   book: BookSnapshot | None = None, liq: dict | None = None,
                   events: dict | None = None, news: dict | None = None,
                   polymarket: dict | None = None, stale: Sequence[str] = ()) -> Snapshot
def htf_bias(trends: dict[str, TrendState], weights: dict[str, float]) -> tuple[float | None, float]   # (bias, coverage)
def exit_inputs(bars: BarStore, symbol: str, event: dict | None = None) -> ExitInputs
def readiness(bars: BarStore, symbol: str, pcfg: dict, baseline: VolumeBaseline | None) -> list[str]
```

`snapshot_inputs` rules (one function for the engine and the backtester):

1. A kind is stale when never seen or when `now - last_ts > stale_after_s[kind]`. Stale inputs are
   passed as None or `{}` and named in `stale`.
2. `oi_1h_ago` = the open interest of the sample from the **same source** whose ts lies in
   `[now - 3660, now - 3540]`, else None.
3. `funding_settled` = `state.settled[symbol]` (the rate actually applied at the last settlement).
4. Liquidations: a source counts only after it has been connected for the last 6 hours, and the totals
   use only counted sources. No counted source: `liq = {}` and `liquidations` is stale.
5. `gap` is stale while the BarStore holds an unfilled 1m gap within the last 60 minutes (the hole
   leaves the decision bars, and entries resume; health lists unfilled gaps of the last 24 hours).
6. Backtest ctx: `MarketCtx(symbol, now, "history", open_interest=` the metrics row with `known_at <=
   now`, `funding_rate=None)`; `funding_settled` from the funding history. Mark, index, mid and book
   stay None.
7. Backtest InputState: `last_trade_ts[symbol]` = `bar.t + 60` of the last replayed 1m bar (so
   `trades` and `bar_1m` are fresh at every decision); ctx is set at each decision (rule 6); book,
   liquidations, headlines and polymarket are never set, so they are stale and named in `stale`, as a
   live engine without those feeds would be. Nothing in the backtest reads a value from the future.

Snapshot fields (fixed):

- `price`: the last trade price (the forming 1m close, else the last closed 1m close). `venue`: the bar
  venue.
- `trends`: a `TrendState` for every timeframe (1w with `trend_ema["1w"]` and strength from ATR(10),
  6.2).
- `atr`: ATR(14) for `{decision_tf, 15m, 1h, 4h, 1d}`.
- `vwap_24h`: `rolling_vwap(bars_1m, 1440, 10)` (the closed 1m bars inside the last 24 hours, at least
  1430 of them); used for extension and pullbacks. `session_vwap`: since 00:00 UTC, display only, None
  for the first 240 minutes.
- `flow`: `{"buy_ratio_5m", "buy_ratio_15m", "buy_ratio_1h", "cvd_slope_30m"}` from closed 1m bars.
- `volume_z`: `baseline.z(end, volume)` of `indicators.rolling_volume` of the last three closed 5m bars:
  the volume of the 15 minutes that end at the decision, against the same 15 minutes on earlier days.
  None when those three bars are not consecutive or the baseline has too few samples.
- `oi_change_1h`: `(ctx.open_interest - oi_1h_ago) / oi_1h_ago`, a fraction.
- `price_change_1h`, `price_change_24h`: fractions from closed 1m bars.
- `funding_8h`: the last **settled** rate normalised to 8 hours (live and in a backtest);
  `funding_now_8h`: the rate accruing now, display only.
- `book_imbalance`, `spread_frac`: from the book. Book imbalance is journaled, not scored, until a
  recorded book history makes it testable.
- `liq`: `{}` unless counted sources exist; else `{"long_usd_5m", "short_usd_5m", "long_usd_15m",
  "short_usd_15m", "long_usd_1h", "short_usd_1h", "avg_15m_6h_long", "avg_15m_6h_short", "climax"}`.
  `climax`: the last 5 minutes' total >= 3 x the average 5-minute total of the last 6 hours and >=
  `strategy.liq_climax_floor_usd[symbol]`.
- `cascade`: True when `liq.climax` is True or `regime.price_shock` is True; False when both are known
  and false (or price shock is known false and liquidations are unavailable); None when price shock is
  unknown.
- `regime`: `regime.classify`. `bias`, `coverage`: `htf_bias`. `structure_15m`:
  `indicators.structure` on 15m.
- `events`: `EventCalendar.state` (never `{}`). When the caller passes None or `{}`, `build_snapshot`
  uses the fail-closed state `{"blackout": True, "next_title": None, "next_ts": None,
  "minutes_to_next": None, "kind": None, "source": "none"}` and adds `calendar` to `stale`, so a
  missing event state blocks entries instead of allowing them. `news`, `polymarket`: `{}` when
  unavailable; otherwise the digests of 6.15 (`news`: `count_1h, sentiment_1h, security_alert, top`;
  `polymarket`: one list per group plus `fed_cut_next`, `fed_cut_d24h`).
- `stale`: names from `trades, bar_1m, ctx, book, liquidations, calendar, headlines, polymarket, gap,
  venue_switch`. `readiness`: unmet requirements (section 5).

`htf_bias`: numerator = `sum(w * dir * (0.5 + 0.5 * strength))` over **known** weighted timeframes;
denominator = the sum of **all** weights; `coverage` = known weight / all weight; bias None when
coverage is 0. A missing timeframe pulls the bias toward 0 instead of handing its weight to the rest.

`exit_inputs` (closed bars only, the same live and in a backtest): `atr` = ATR(14) of 5m, 15m and 1h;
`swing_low_15m` / `swing_high_15m` = the latest confirmed 15m swing (left = right = 2) or None;
`trend_1h` = the 1h trend direction, or None when unknown; `minutes_to_event` and `event_kind` from the
event state, **only when its source is `forexfactory` or `file`** (minutes until the next high-impact
window starts, 0 inside one; None when none is known). With fixed windows or the fail-closed state both
are None: fixed windows block entries and never move a position (6.5). The caller computes it once per
symbol per closed 1m bar, after the bar is in the store, with the event state for `bar.t + 60`.

### 6.7 signals.py — the owner's method, made explicit

```python
class Strategy:
    def __init__(self, strategy_cfg: dict, risk_cfg: dict, costs: dict, decision_tf: str = "5m")
    def evaluate(self, snap: Snapshot, bars: BarStore) -> list[Setup]
def passes_variant(setup: Setup, snap: Snapshot, strategy_cfg: dict, tz: str) -> Reject | None
```

The owner trades momentum with the higher-timeframe trend, reads the wicks and who is buying, puts the
stop where the idea is wrong and the loss affordable, and follows the price with the stop once it
pays. `evaluate` returns a Setup whenever a trigger fired on the last closed decision bar `b`, blocked
or not, so the journal and the shadow run can say what each filter did. `Setup.ts = tf_end(b.t)`.
Several kinds may fire for one side; each is its own Setup. `strategy_cfg` is the base strategy
section; `risk_cfg` (the base risk section) supplies `min_stop_pct` and `max_cost_share`; `costs` is
`pcfg["costs"]`, for the cost floor. `Setup.atr` = ATR(14) of 15m.

**Triggers** (decision timeframe `D`, last closed bar `b`, the bar before it `p`):

- *breakout* (long): the nearest level `L` from `levels.breakout_levels` with `p.c <= L < b.c`, and
  `b.c > b.o`. A Donchian level also needs a **base**: at least 2 touches (a bar high within `0.25 x
  ATR(15m)` of `L`, at least 3 bars apart) inside the lookback, and a lookback range <= `base_max_atr x
  ATR(1h)`. Mirror for short. `Setup.level = L`, `level_kind` = the Level's kind.
- *pullback* (long): `structure_15m == +1` and the 1h trend +1; one of the last 3 `D` bars had its low
  within `0.3 x ATR(15m)` of EMA20(15m) or `vwap_24h` (whichever is the closer level below price);
  `b.c` above `p.h` and above EMA20(15m). `Setup.level` = the pullback low (the lowest low of the last
  4 closed 15m bars and the `D` bars since), `level_kind = "pullback"`. Mirror for short.
- *reclaim* (long): a level from {the latest confirmed 15m swing low, the prior day's low, today's Asia
  low} that one of the last 3 `D` bars traded at least `0.2 x ATR(15m)` below, with `b.c` back above
  it, **and** a confirmation: `cvd_divergence(long)` is True, or the long liquidations of the last 15
  minutes are >= 2 x their 6-hour 15-minute average (when known). With no confirmation known there is
  no reclaim (fail closed). Mirror for short. `Setup.level` = the reclaimed level.
- *donchian* (the first draft's breakout, for the `loose` book): `b.c` above the highest high of the
  `breakout_lookback` (12) `D` bars before `b`, and `b.c > b.o`. Mirror for short.

**Trigger ids** (one entry per id per book): breakout, reclaim and donchian
`f"{symbol}:{side}:{kind}:{round_tick(level)}"`; pullback `f"{symbol}:{side}:pullback:{round_tick(pullback
low)}"`. Book keeps used ids (6.11).

**Stops** (`Setup.stops`; `Setup.stop = stops["15m"]`; the entry reference is `snap.price`):

- `"15m"` (the default basis): breakout and donchian: the tighter (closer to entry, still below it) of
  `L - 0.5 x ATR(15m)` and the latest confirmed 15m swing low `- 0.1 x ATR(15m)` (when that swing is
  below entry); pullback: pullback low `- 0.25 x ATR(15m)`; reclaim: the sweep's extreme `- 0.2 x
  ATR(15m)`. Then the **floor**: the distance is at least `risk.stop_floor(entry, ATR(15m), "15m",
  strategy_cfg, risk_cfg, costs, snap.spread_frac)` = `max(min_stop_pct x entry, stop_min_atr x
  ATR(15m), config.cost_floor(costs, max_cost_share, spread) x entry)`; a closer stop is moved out to
  the floor, never in. The cost part guarantees that fees and slippage stay within `max_cost_share` of
  the planned loss: at the default costs it is 0.54% of the price, so a tight BTC setup gets a wider
  stop (and a lower leverage rung) instead of being skipped for costs.
- `"5m"` (the `stop5m` book): breakout and donchian: the lowest low of the last 3 `D` bars `- 0.2 x
  ATR(D)`; pullback: the lowest low of the last 4 `D` bars `- 0.25 x ATR(D)`; reclaim: the sweep's
  extreme `- 0.2 x ATR(D)`; floor `min_stop_pct x entry` only (settings validation keeps
  `min_stop_pct` at or above the cost floor of every 5m-basis book; the Book widens for the live spread,
  6.11).
- Mirror everything for short. A stop that cannot be computed is None (with a blocker for the default
  basis).

**Target and room**: `Setup.target` = the nearest level from `levels.target_levels` beyond `entry + 0.1
x ATR(1h)` in the trade's direction (pivots, prior day and week, period opens and the recent extremes
of 6.4). `room_r[basis] = |target - entry| / |entry - stops[basis]|`. No level found among enough
history: open sky (`target` None, `room_r` = `inf`). Not enough history (`target_levels` returned
None): `room_r` None and the safety blocker `room_unknown`. A basis whose stop is None has `room_r`
None as well (its book rejects with `stop`, never `room_unknown`).

**Components** (each 0..1; `s` = +1 long / -1 short; `sbr(x)` = the buy ratio seen from the side,
`buy_ratio` for a long and `1 - buy_ratio` for a short):

- `trend = clamp(s * bias, 0, 1)` (0 when bias is None).
- `setup`: starts at 0.4. Breakout and donchian: +0.2 when `b` closed in its top 25% of range (bottom
  25% for a short), +0.2 when `b.v >= 1.5 x` the mean volume of the 20 bars before it, +0.2 for a
  prior-day or 1h-pivot level. Pullback: +0.2 for a rejection wick on `b` (lower wick >= 40% of range
  for a long), +0.2 when the pullback held EMA50(15m), +0.2 when the 1h trend strength >= 0.5.
  Reclaim: +0.3 for CVD divergence, +0.3 for a liquidation spike. Then -0.3 when the **signed
  extension** `ext_atr = s x (price - vwap_24h) / ATR(1h)` > 1.5: how far price already ran *in the
  trade's direction* from the 24h VWAP, in hourly ATRs (a long below the VWAP is not extended).
  Unknown VWAP or ATR(1h): the penalty applies. Clamp 0..1.
- `flow` (kind-aware; unknown taker flow scores 0 with the reason "taker flow unavailable"): breakout
  and donchian: `0.7 x clamp((sbr(15m) - 0.5) / 0.05, 0, 1) + 0.3 x [sign(cvd_slope_30m) == s]` (full
  marks at 55% taker buys with CVD agreeing); pullback: `0.4 x clamp((sbr(dip) - 0.40) / 0.10, 0, 1) +
  0.6 x clamp((sbr(b) - 0.50) / 0.05, 0, 1)`, where the dip is the 3 `D` bars before `b` (the sellers
  were not aggressive, then buyers stepped in); reclaim: 1.0 with CVD divergence, else 0.5 with a
  liquidation spike, else 0.
- `participation` (kind-aware): breakout and donchian: `0.5 x clamp((volume_z + 0.5) / 2.5, 0, 1) + 0.5
  x [b.v >= 1.5 x mean(v of the 20 bars before)]`; pullback: `0.6 x [mean v(dip) <= 0.8 x mean v(the 12
  D bars before the dip)] + 0.4 x [b.v >= mean(v of the 20 bars before)]` (a quiet dip is the good
  case); reclaim: `clamp((volume_z + 0.5) / 2.5, 0, 1)`. An unknown volume_z scores 0 for its part.
- `positioning = 0.6 x oi_part + 0.4 x funding_part`. `oi_part`: 0.5 (known, neutral) when
  `|oi_change_1h| < 0.003` or `|price_change_1h| < 0.25 x ATR(1h) / price`; else 1 when `s x
  price_change_1h > 0` and `oi_change_1h > 0` (new positions on the trade's side), 0.4 when `s x
  price_change_1h > 0` and OI fell (a squeeze, weaker), 0 when `s x price_change_1h <= 0`. For a
  reclaim the last case differs: 1 when `s x price_change_1h < 0`, `oi_change_1h > 0` and `s x
  funding_8h <= 0` (the other side added into the sweep and is now trapped). Unknown input: 0.
  `funding_part`: 1 when `|funding_8h| <= 0.0001` or the other side pays, 0 when `s x funding_8h >
  funding_crowded_8h`, linear in between; unknown: 0.
- `context` starts at 1.0: regime `range` -0.4, `unknown` -0.4; an opposing rejection wick on the last
  closed 15m bar (upper wick >= 50% of range for a long) -0.4; a recent failed breakout on `D` for this
  side -0.3. An unknown input applies its penalty in full. Clamp 0..1.
- `score = sum(weights[k] x component[k])`, rounded to 0.1.

**Blockers** (`Setup.blockers`, code -> plain sentence; the Setup is still returned).

*Safety* blockers (`SAFETY_BLOCKERS`) apply to every book and cannot be ignored:

- `price_unknown`: price is None.
- `stale`: `trades`, `bar_1m`, `gap` or `venue_switch` in `stale` ("data stale: trades 41 s old").
- `not_ready`: readiness is not empty ("not ready: 4h trend 120/255 bars").
- `coverage`: `coverage < min_htf_coverage` (0.8) ("higher timeframes unknown (coverage 0.67)").
- `room_unknown`: not enough history for the room check.
- `event`: `events.blackout` ("CPI in 22 min: no new entries around high-impact releases").
- `cascade`: `cascade` is True ("liquidation cascade in progress: wait for it to settle"), or None
  ("cascade guard blind: no liquidation feed and no price-shock data").
- `security`: `news_guard == "enforce"` and the symbol's news digest has `security_alert` set (a
  hack, exploit or depeg headline about it in the last hour, 6.15).
- `no_stop`: the stop for the default basis could not be computed ("not enough history yet").

*Filter* blockers (`FILTER_BLOCKERS`) apply unless a book lists their code in `ignore_blockers`:

- `bias`: `s x bias < bias_min` (0.40) ("against the higher-timeframe trend (bias +0.12)").
- `structure`: `structure_15m != s` ("15m structure is not up").
- `daily`: the 1d trend is known and equals `-s` ("the daily trend is down").
- `regime`: the regime is not in `allowed_regimes[kind]` ("ranging (ADX 15): breakouts need a trend").
- `extension`: `ext_atr > max_extension_atr` (2.5), or `ext_atr` unknown ("too extended: 2.8 hourly
  ATRs above the 24h VWAP", "extension unknown: 24h VWAP not ready").
- `chase`: a breakout entry more than `chase_atr x ATR(15m)` beyond `L` ("chasing: 0.9 ATR past the
  level").
- `funding`: `s x funding_8h > 2 x funding_crowded_8h` ("funding crowded: +0.12%/8h").

The room check depends on the stop basis, so `passes_variant` applies it per book.

**Reasons**: one short plain line per component, for example "Higher timeframes up: 1w ▲ 1d ▲ 4h ▲ 1h
▲ 15m ▲ (bias +0.82)", "5m closed above yesterday's high 98,450 on 1.7x volume", "Buyers took 58% of
taker volume over 15m", "Volume +1.8σ for a Tuesday 09:00 PT", "OI +1.2% in 1h with price up: new
longs", "Funding +0.004%/8h: not crowded", "Trending (ADX 27)", "3.1R of room to 99,900".
`features` digest: `bias, coverage, room_r, ext_atr, buy_ratio_15m, cvd_slope_30m, volume_z,
oi_change_1h, funding_8h, regime, spread_frac, stop_pct (per basis), level, level_kind, cascade,
news_count_1h, news_sentiment_1h, fed_cut_next, fed_cut_d24h` (the last four from `snap.news["count_1h"]`,
`snap.news["sentiment_1h"]`, `snap.polymarket["fed_cut_next"]` and `snap.polymarket["fed_cut_d24h"]`,
None when unavailable). The ShadowBook adds `"books"` to the features it records (6.11).

**passes_variant** (in order, the first failure wins; returns None when the setup passes):

1. any safety blocker -> its code and sentence;
2. any filter blocker not in `ignore_blockers` -> its code and sentence;
3. kind not in `kinds` -> `kind`;
4. the book's `stop_basis`: `stops[basis]` None -> `stop` ("no stop for this basis"); `room_r` None ->
   `room_unknown`; `< min_rr` -> `room` ("only 1.4R of room to the 1h level at 98,950");
5. score below `min_score` -> `score`;
6. `require_confirm` and (`flow < 0.5` or `participation < 0.5`) -> `confirm`;
7. `min_volume_z` set, the kind is breakout, donchian or reclaim, and volume_z is None or lower ->
   `volume`;
8. `hours_pt` set and the local hour of `setup.ts` outside `[start, end)` (wraps when start > end) ->
   `hours`.

### 6.8 risk.py

```python
def liquidation_price(side: str, entry: float, leverage: float, mmr: float,
                      margin: float | None = None, qty: float | None = None) -> float
from ctmc.perps.config import cost_frac, cost_floor          # re-exported: one definition
def stop_floor(entry: float, atr_15m: float | None, basis: str, strategy_cfg: dict, risk_cfg: dict,
               costs: dict, spread_frac: float | None = None) -> float | None     # a distance, price units
def widen_stop(side: str, ref: float, stop: float | None, atr_15m: float | None, basis: str,
               strategy_cfg: dict, risk_cfg: dict, costs: dict,
               spread_frac: float | None = None) -> float | None
def open_risk(pos: Position, costs: dict) -> float
def plan_trade(setup: Setup, risk_cfg: dict, costs: dict, mmr: float, max_leverage: float, *,
               basis: str = "15m", spread_frac: float | None = None, price: float | None = None,
               stop: float | None = None, in_event: bool = False, maker_entry: bool = False) -> Plan | Reject
class RiskGate:
    def __init__(self, risk_cfg: dict, tz: str)
    def allow(self, broker, setup: Setup, plan: Plan, now: float,
              pending: Mapping[str, PendingOrder]) -> Reject | None
    def status(self, broker, now: float) -> str
```

`mmr` is `pcfg["maintenance_margin"][symbol]`; `max_leverage` is `pcfg["max_leverage"][symbol]`.

- Isolated liquidation, fees ignored: long `entry * (1 - 1/L) / (1 - mmr)`, short `entry * (1 + 1/L) /
  (1 + mmr)`. With the current margin (after funding): long `(entry - margin/qty) / (1 - mmr)`, short
  `(entry + margin/qty) / (1 + mmr)`. Requires `L >= 1` and `0 < mmr < 1/L`.
- `cost_frac` = `2 x taker_fee + (entry_slippage_bps + stop_slippage_bps) / 1e4 + (spread or 0)`;
  `cost_floor(costs, share, spread)` = `max(0, (cost_frac / share - (2 x taker_fee + stop_slip)) x
  1.02)`: the smallest stop distance (a fraction of the price) at which the modelled costs are at most
  `share` of the planned loss, with 2% headroom. Both live in `config.py` (settings validation uses
  them) and `risk.py` re-exports them.
- `stop_floor`: basis `"15m"`: `max(min_stop_pct x entry, stop_min_atr x atr_15m, cost_floor(costs,
  max_cost_share, spread) x entry)`, None when `atr_15m` is None; basis `"5m"`: `max(min_stop_pct,
  cost_floor(costs, max_cost_share, spread)) x entry`. The settings passed are the caller's: the
  Strategy passes the base sections, a Book its own.
- `widen_stop`: the stop moved out (never in) so that `|ref - stop| >= stop_floor(...)`; None when the
  stop or the floor is None. A stop already on the wrong side of `ref` is returned unchanged
  (`plan_trade` rejects it).
- `open_risk(pos)`: what the position still loses if its current stop fills now, net: `stop_fill =
  stop x (1 - s x stop_slip)`; `max(0, qty x s x (entry - stop_fill) + qty x stop_fill x taker_fee +
  fees_paid + funding_paid)` (the open qty's unallocated entry fees and funding count; realized partials
  are already in the day's net). A position riding beyond its costs has open risk 0.
- `plan_trade` (`price` overrides `setup.entry` as the reference and `stop` overrides
  `setup.stops[basis]`; the Book uses both to plan with a widened stop and to re-plan at the actual
  fill):
  1. `stop = stop if given else setup.stops.get(basis)`; None -> Reject `stop` "no stop for this basis".
  2. **Cap**: with `risk_by_score` non-empty, the highest band whose min score <= `setup.score` (below
     the first band -> Reject `band` "score below the lowest risk band"); else `max_loss_usd`.
  3. **Leverage candidates**: `size_mode == "fixed"`: `[leverage]` (over the symbol's maximum -> Reject
     `leverage` "10x is over the 5x limit", never clamp). `"fit_leverage"`: `leverage_ladder`
     (descending), skipping rungs above the symbol's maximum. `"fit_margin"`: `[leverage]`, then step 6.
  4. For each candidate `L`, in order: `slip = 0 if maker_entry else entry_slippage_bps / 1e4 +
     (spread_frac / 2 if known)`; `fill = ref * (1 + s * slip)`; the stop must be on the losing side and
     `|fill - stop| / fill >= min_stop_pct` (else Reject `stop`); `stop_fill = stop * (1 - s *
     stop_slippage_bps / 1e4 * (event_slip_mult if in_event else 1))`; `notional = margin_usd * L`, `qty
     = notional / fill`; `fees_est = notional * (maker_fee if maker_entry else taker_fee) + qty *
     stop_fill * taker_fee`; `planned_loss = qty * s * (fill - stop_fill) + fees_est`; `cost_usd =
     fees_est + qty * |stop - stop_fill| + qty * |fill - ref|`; `cost_r = cost_usd / planned_loss`; `liq =
     liquidation_price(...)`.
     - `cost_r > max_cost_share` -> Reject `cost` at once (cost_r does not depend on leverage): "fees and
       slippage are 31% of the risk: stop too tight for the costs". With stops widened to the cost
       floor this is a guard, not a filter: it fires only on a spread the floor did not see.
     - the stop must sit between the fill and `liq` with `|fill - stop| <= |fill - liq| / liq_buffer`,
       `planned_loss <= cap`, and `notional >= min_notional_usd`; otherwise try the next rung.
     The first rung that passes is the plan. If none passes, the last rung's failure: `loss_cap` "stop too
     wide for a $15 loss even at 5x" (fit_leverage) or "planned loss $18.40 is over the $15.00 cap"
     (fixed), `stop` "stop beyond half way to liquidation", or `notional`.
  5. The Plan keeps `cost_usd`, `cost_r`, `cap`, `leverage`, `basis` and `maker`.
  6. `fit_margin` only (no default book uses it): scale qty, notional, margin and fees by `min(1, cap /
     planned_loss)`; Reject `notional` when the notional falls below `min_notional_usd`.
- **Leverage bands at the default costs** (cap $15, margin $100, fit_leverage, floor 0.54%): a stop of
  0.54-0.60% of the price plans at 20x, 0.60-1.35% at 10x, 1.35-2.85% at 5x; wider is `loss_cap`. The
  owner's 10x/20x habit therefore holds for normal stops, and 5x is what a wide, uncertain stop gets.
  Books are compared in R first, dollars beside (section 7), because leverage changes dollars, not R.
- `RiskGate.allow` (per book; `pending` = that book's queued **entries** only, which count as open; the
  Book never passes closes; returns None when allowed):
  1. one position or pending entry per symbol -> `symbol_open`;
  2. `max_open_positions` and `max_same_direction` over open plus pending -> `max_open`,
     `same_direction`;
  3. **cluster risk**: `open_risk` of same-direction positions plus same-direction pending planned
     losses plus `plan.planned_loss` <= `cluster_risk_usd` (30: two full-risk trades in one direction; a
     riding position frees its share) -> `cluster`;
  4. **daily loss with open risk**: `day_net - all open risk - pending planned losses -
     plan.planned_loss >= -daily_loss_usd` (45), where `day_net` is the realized net of the local day
     -> `daily_loss`;
  5. cooldown: a position on the same symbol and side closed as a **loss** (`r_multiple <= -0.25`;
     scratches never count) less than `cooldown_after_loss_min` ago -> `cooldown`;
  6. losing streak: the last `losing_streak_pause[0]` finished positions, scratches skipped, were all
     losses and the last closed less than `losing_streak_pause[1]` minutes ago -> `streak`.
  Free margin is checked by the broker (`margin`).
- `RiskGate.status(broker, now)`: one plain line for the desk about blocks that stop **every** new
  entry, "" when none: the losing-streak pause ("paused after 3 losses in a row until 14:30 PT"), else
  the daily limit when `day_net - all open risk <= -daily_loss_usd` ("daily loss limit: -$38.20
  realized, $9.00 at risk of $45"). Per-symbol blocks (cooldown, symbol open) are not listed.

### 6.9 exits.py

```python
class ExitManager:
    def __init__(self, exits_cfg: dict, costs: dict)
    def on_bar_close(self, pos: Position, bar: Bar, xin: ExitInputs, now: float) -> list[Action]
    def breakeven_stop(self, pos: Position) -> float
```

Called once per closed 1m bar per open position, **after** the broker checked that bar (stop,
liquidation, partial; the broker already updated the water marks with `bar.h`/`bar.l`). It **never
changes the position**; it only returns actions, and the Book applies them through the broker, which
saves every change. `now = bar.t + 60` live and in a backtest. `atr_trail = xin.atr[trail_tf]`,
`atr_15m = xin.atr["15m"]`.

1. `fav_r = s * (high_water - entry) / r_dist`; `cur_r = s * (bar.c - entry) / r_dist`. A position is
   **proven** when `pos.trail_active or pos.breakeven_done`: the trade paid enough to earn a trail or a
   real breakeven (a stop moved for an event does not count).
2. **Event policy** (`xin.minutes_to_event` is not None and <= `event_exit_min`; only a real calendar
   sets it, 6.5): `event_policy == "flatten"` -> `close("event")`; `"protect"` -> when `fav_r >= 0.5`,
   breakeven is not done and `pos.meta` has no `event_protect`, propose the breakeven stop (reason
   `stop_breakeven`) with a `flag` action `event_protect` (the broker sets `pos.meta["event_protect"]`
   and leaves `breakeven_done` False); `"hold"` -> nothing.
3. **Max hold**: limit = `max_hold_trailing_h` when proven, else `max_hold_h` (None = no limit); `now -
   opened_at >= limit` -> `close("time")`. The base 12 hours for proven positions is the owner's "let
   winners ride", tested against the `quick` book (4 hours) and the `ride` book (48 hours).
4. **Laggard exit** (optional, off in base): `time_stop_h` set, `now - opened_at >= time_stop_h`,
   `cur_r < time_stop_min_r` and not proven -> `close("time")`. Always on current R, never on the best
   excursion.
5. **Breakeven**: not done, `breakeven_at_r` not None, `s * (high_water - entry) >= max(breakeven_at_r
   * r_dist, breakeven_min_atr * atr_15m)` (unknown ATR: not yet), and, when `breakeven_needs_swing`, a
   confirmed 15m swing low above entry (long; mirror for short); in a book with `be_after_partial`,
   only after the partial filled. Candidate stop = the better (for the trade) of `breakeven_stop(pos)`
   and `swing_low_15m - 0.1 * atr_15m`; reason `stop_breakeven`; also a `flag` action
   `stop_breakeven` (the broker sets `breakeven_done`), even when a tighter trail candidate wins. An
   earlier `event_protect` move does not count as done.
6. **Trail**: `fav_r >= trail_after_r` and `atr_trail` known. `chandelier`: `dist =
   max(trail_atr_mult * atr_trail, min_trail_atr * atr_15m, min_trail_r * r_dist)` (with
   `flip_tighten_atr` in place of `trail_atr_mult` once flipped); candidate `high_water - s * dist`.
   `swing`: candidate `swing_low_15m - 0.25 * atr_15m` (long). Reason `stop_trail` (`trend_flip` once
   flipped). The broker sets `trail_active` on a `stop_trail` move (6.10).
7. **Trend flip**: `trend_1h == -s` (unknown is not a flip) and not flipped -> `flag trend_flip`,
   candidate `bar.c - s * max(flip_tighten_atr * atr_trail, min_trail_r * r_dist)`, reason
   `trend_flip`.

- A stop only moves in the trade's favour and stays strictly on the losing side of `bar.c`. At most one
  `move_stop` per call: the tightest valid candidate, with its reason. A close action ends the call (no
  other actions with it).
- `breakeven_stop` (a stop-out there nets 0 after both fees and stop slippage): long `E * (1 + taker) /
  ((1 - taker) * (1 - stop_slip))`, short `E * (1 - taker) / ((1 + taker) * (1 + stop_slip))`, with
  `stop_slip = stop_slippage_bps / 1e4`.
- A close action fills at the next price through `Book.fill_pending` with entry-style slippage and the
  taker fee.

### 6.10 paper.py — the broker owns every position change

```python
class PerpsPaperBroker:
    def __init__(self, variant: str, costs: dict, starting_equity: float, mmr: dict[str, float],
                 store: PerpsStore | None = None, clock=time.time)
    positions: dict[str, Position]              # by symbol
    realized: float                             # cumulative net of closed pieces
    def restore(self) -> None
    def equity(self, marks: dict[str, tuple[float, float]], now: float, max_age_s: float) -> float | None
    def free_margin(self) -> float
    def day_net(self, now: float, tz: str) -> float
    def open_risk(self, symbol: str | None = None, side: str | None = None) -> float
    def recent_positions(self, n: int = 20) -> list[ClosedTrade]   # one combined row per finished position, newest last
    def open(self, plan: Plan, setup: Setup, ts: float, *, partial_px: float | None = None,
             partial_pct: float = 0.0, venue: str = "") -> Position | Reject
    def check_tick(self, symbol: str, lo: float, hi: float, ts: float, in_event: bool = False) -> list[ClosedTrade]
    def check_bar(self, symbol: str, bar: Bar, ts: float, in_event: bool = False,
                  late: bool = False) -> list[ClosedTrade]
    def check_liquidation(self, symbol: str, mark: float, ts: float) -> ClosedTrade | None
    def close(self, symbol: str, px: float, ts: float, reason: str, fraction: float = 1.0,
              maker: bool = False) -> ClosedTrade
    def apply(self, symbol: str, actions: list[Action], ts: float) -> bool   # move_stop and flag only; True if changed
    def settle_funding(self, symbol: str, rate: float, interval_h: float, mark: float,
                       ts: float) -> tuple[float, ClosedTrade | None]   # (payment, liquidation if margin ran out)
```

- **Ownership**: only the broker changes a Position and only the broker writes it. It updates the water
  marks with every price it checks, before evaluating fills: `lo`/`hi` in `check_tick`, `bar.l`/`bar.h`
  in `check_bar`; live, the minute that contains the fill uses only ticks after the fill. So `mfe_r` and
  `mae_r` include the exit bar. `apply` handles `move_stop` (sets `stop` and `stop_reason`; a
  `stop_trail` move sets `trail_active`; a move that would loosen the stop, or put it on the winning
  side of the last price, is ignored) and `flag` (`stop_breakeven` sets `breakeven_done`, `trend_flip`
  sets `flipped`, `event_protect` sets `meta["event_protect"] = True` and leaves `breakeven_done`
  False), and saves the position in one transaction when anything changed. Close actions are not
  executed here: the Book queues them. `open_risk(symbol, side)` sums `risk.open_risk` over the matching
  open positions.
- `open`: Reject `symbol_open` when the symbol is already open, Reject `margin` when `plan.margin + entry
  fee > free_margin()`. Fill = `plan.fill`, fee = `plan.notional * (maker_fee if plan.maker else
  taker_fee)`. Water marks start at the fill; `qty0 = qty`, `r_usd = plan.planned_loss`, `r_dist = |fill
  - stop|`, `partial_px`, `partial_pct` and `venue` as given; `score`, `kind` and `trigger_id` from the
  setup; `meta` gets `cost_usd`, `cost_r`, `cap`, `basis`, `level` and `target` from the plan and setup.
- Every `ClosedTrade` copies `score`, `kind` and `trigger_id` from its position and carries `meta["r_usd"]`
  and `meta["cost_usd"]` for the **whole** position (not the piece's share), so stats can combine pieces.
- **check_bar order** (worst case, deterministic):
  1. the bar opens at or through the liquidation price -> liquidation;
  2. else it opens at or through the stop -> fill at `bar.o * (1 - s * stop_slip)`;
  3. else its range touches the stop (`bar.l <= stop` for a long, `bar.h >= stop` for a short) -> fill at
     `stop - s * max(stop_slip * stop, overshoot_frac * max(0, s * (stop - extreme)))`, where `extreme`
     is `bar.l` (long) or `bar.h` (short): a deep bar fills deeper;
  4. a stop fill at or through the liquidation price is a liquidation;
  5. otherwise a partial fills only when the bar trades **through** the target (`bar.h > partial_px` for
     a long, `bar.l < partial_px` for a short), at the target with the maker fee; a bar that reaches both
     the stop and the target takes the stop.
  `stop_slip` = `stop_slippage_bps / 1e4`, times `event_slip_mult` when `in_event`. A stop fill carries
  `pos.stop_reason`.
- **Replays never act twice**: `check_bar` skips a bar with `bar.t <= pos.checked_t` and sets
  `checked_t = bar.t` after processing it (saved with the position), so a restart that replays minutes
  already processed changes nothing.
- **Late bars** (`late=True`: a 1m bar that arrived after later minutes were processed, from a backfilled
  gap, 6.14): it ignores `checked_t` and does not change it; it checks the bar only when `bar.t` is at
  or after the minute the position opened (`opened_at // 60 * 60`), against the **current** stop and
  liquidation price (worst case: the stop may have been tighter then); it takes no partial; it updates
  `low_water` only (a favourable extreme seen late never unlocks a breakeven or trail that was not
  given at the time); and any fill it causes carries `meta["late_gap"] = True`.
- `check_tick(lo, hi)` uses the running low and high of the trades since the previous check (live checks
  every trade), the same rules with the touched price in place of the bar's extremes, and the same strict
  rule for partials. Live also runs `check_bar` on every closed 1m bar as an idempotent backstop: a closed
  position is gone and `partial_done` prevents a second partial.
- **Liquidation**: when `mark <= liq_price` for a long (live) or per the bar rules above. Accounting: exit
  = the liquidation price, `gross = -margin` of the closed share (the whole isolated margin is lost),
  `fees = f * fees_paid` with **no** exit fee, funding as paid; reason `liquidation`.
- **Piece accounting** for a close of fraction `f` of the open qty: `gross = f*qty * s * (exit - entry)`;
  `fees = f * fees_paid + this exit fee`; `funding = f * funding_paid`; `net = gross - fees - funding`;
  `r_multiple = net / (r_usd * closed_qty / qty0)`; the position keeps `(1 - f)` of qty, margin,
  fees_paid and funding_paid; `realized += net`. `fees_paid` holds only the unallocated entry-fee share of
  the open qty; an exit fee goes only into its own piece. `Position.realized` is informational and never
  added to equity.
- **Funding**: `payment = qty * mark * rate * s` (positive = paid; longs pay positive funding). It is added
  to `funding_paid`, taken from the isolated `margin` (received funding adds to it), and `liq_price` is
  recomputed from the new margin. Margin at or below zero is a liquidation. A settlement at T applies to a
  position if and only if `opened_at < T`, it is still open at T, and `T > pos.funding_ts`; applying it
  sets `funding_ts = T`, saved with the funding row in the same transaction, so a replayed settlement is
  never paid twice. Settlements are applied by timestamp even when the bar that contains T is missing.
- `equity(marks, now, max_age_s)`: `starting_equity + realized + sum(open: unrealized(mark) - fees_paid -
  funding_paid)`; a mark older than `max_age_s` (or missing) makes the result None, and that equity sample
  is skipped (reports print n/a). `free_margin() = starting_equity + realized - sum(open: margin +
  fees_paid)`.
- `recent_positions(n)`: one combined `ClosedTrade` (piece 0) per finished position: gross, fees, funding
  and net summed over its pieces; `reason` = the final piece's; `r_multiple = net / r_usd`; `partial`
  False; `meta["pieces"] = k`. RiskGate, trade alerts and the desk use these rows.
- **Ids**: position id `f"{variant}-{symbol}-{int(opened_at * 1000)}"`; `ClosedTrade.id` = the position id
  and `piece` = 1, 2, ... in order; fill id `f"{position_id}:{seq}"` with seq 0 for the entry. Fill dict
  keys: `id, ts, variant, symbol, side, kind (entry|partial|exit|liquidation), px, qty, fee, reason`.
- Every state change is written to the store atomically (position row, fill row and trade row in one
  transaction) when a store is attached.

### 6.11 book.py — the shared per-book pipeline

```python
class Book:
    def __init__(self, vcfg: dict, pcfg: dict, store: PerpsStore | None = None, clock=time.time)
    name: str; broker: PerpsPaperBroker; gate: RiskGate; exits: ExitManager
    pending: dict[str, PendingOrder]                     # by symbol, at most one per symbol
    def consider(self, setup: Setup, snap: Snapshot, now: float) -> Decision | None
    def fill_pending(self, symbol: str, px: float, ts: float, *, bar: Bar | None = None,
                     spread_frac: float | None = None, in_event: bool = False) -> FillResult
    def expire_pending(self, now: float) -> list[Decision]
    def drop_pending(self, now: float, code: str = "shutdown") -> list[Decision]
    def note_skip(self, symbol: str, now: float, code: str, reason: str,
                  setup: Setup | None = None) -> Decision
    def on_tick(self, symbol: str, lo: float, hi: float, ts: float, in_event: bool = False) -> list[ClosedTrade]
    def on_mark(self, symbol: str, mark: float, ts: float) -> list[ClosedTrade]
    def on_bar_1m(self, symbol: str, bar: Bar, xin: ExitInputs, in_event: bool = False) -> list[ClosedTrade]
    def on_late_bar(self, symbol: str, bar: Bar, ts: float) -> list[ClosedTrade]
    def settle_funding(self, symbol: str, rate: float, interval_h: float, mark: float, ts: float) -> list[ClosedTrade]
    def rearm(self, symbol: str, close_15m: float, atr_15m: float | None, now: float) -> None
    def used(self, trigger_id: str, now: float) -> bool
@dataclass
class FillResult:
    decisions: list[Decision]; opened: list[Position]; closed: list[ClosedTrade]
def decide_all(books: Sequence[Book], setups: Sequence[Setup], snaps: Mapping[str, Snapshot],
               now: float, symbols: Sequence[str]) -> list[Decision]
class ShadowBook:
    def __init__(self, pcfg: dict, books: Sequence[Book], store: PerpsStore | None = None)
    def consider(self, setup: Setup, snap: Snapshot, now: float) -> None
    def fill_pending(self, symbol: str, px: float, ts: float, bar: Bar | None = None,
                     spread_frac: float | None = None) -> None
    def on_bar_1m(self, symbol: str, bar: Bar, xin: ExitInputs, in_event: bool = False) -> list[ShadowOutcome]
    def on_late_bar(self, symbol: str, bar: Bar, ts: float) -> list[ShadowOutcome]
    def settle_funding(self, symbol: str, rate: float, interval_h: float, mark: float, ts: float) -> None
```

The engine and the backtester drive books **only** through this module; neither calls a broker, gate or
exit manager directly.

- `consider`: an id already used (and not re-armed) -> skip `used` "already traded this level". Otherwise
  `passes_variant` -> **widen** the book's stop: `stop = risk.widen_stop(side, snap.price,
  setup.stops[basis], setup.atr, basis, book strategy, book risk, costs, snap.spread_frac)`; when it
  moved, re-check the room from it (`|target - price| / |price - stop| >= min_rr`, open sky passes; else
  skip `room`) -> `plan_trade(basis=stop_basis, stop=stop, spread_frac=snap.spread_frac)` ->
  `gate.allow(..., pending=` the book's pending **entries** only`)`; a pass queues a
  `PendingOrder(kind="entry", venue=snap.venue, ...)` and returns None; a failure returns the skip
  `Decision` with the Reject's code and sentence. The trigger id is used up either way (and saved, so a
  restart keeps it).
- **Entry modes**: `market`: the order fills at the next price. `retest` (breakout and donchian kinds
  only; other kinds enter at market): a limit at the broken level `L`, valid `retest_minutes`; when the
  last price is already through `L` at the decision, the order fills at the next price as a market entry.
- `decide_all`: per book, sort the boundary's setups by (score descending, `room_r` for the book's basis
  descending, index in `symbols`, long before short, kind order breakout > pullback > reclaim > donchian)
  and call `consider` in that order, so the best setups get the slots and pending entries count against
  the limits. A `room_r` of None sorts as minus infinity. The order never depends on which symbol's
  data arrived first.
- `fill_pending` (live: each trade on that symbol while an order is pending, `px` = its price; backtest:
  the next 1m open, `px = bar.o`, with `bar`):
  - an entry with `expires_at <= ts` is never filled (`expire_pending` journals it);
  - a **market** entry: the stop is widened to the book's floor measured from `px` (`widen_stop` with
    `setup.atr` and `spread_frac`), re-planned with `plan_trade(..., price=px, stop=widened)`, and its
    room re-checked from the fill (`|target - fill| / |fill - stop| >= min_rr`); a failure is a skip
    `moved` "price moved away";
  - a **retest** limit fills only when a later trade or bar trades **through** it (long: `bar.l <
    limit`, or a trade below it), at the limit (at `bar.o` when the bar opened through it), with the
    maker fee and no slippage. Its stop is the wider of `setup.stops[basis]` and the retest low `- 0.25 x
    setup.atr` (long; mirror for short; the retest low is the fill bar's low in a backtest, live the
    lowest `px` seen since the order was queued, the filling trade included), then widened to the floor
    from the fill and re-planned with `maker_entry=True`; the same room check, a failure is `moved`;
  - a **close** fills at `px` moved against the position by `entry_slippage_bps` (plus half the spread
    when known) with the taker fee. A close for a symbol whose position is already gone is dropped
    without a fill or a Decision; while a close is pending for a position, a second close for it is
    ignored (the first one stands).
- **The Book records** every final Decision in its store (when one is attached) and returns it; callers
  never record decisions themselves. Likewise it records shadow outcomes (ShadowBook) and trigger ids.
- `in_event` (stop slippage x `event_slip_mult`) is True while the event state's `blackout` is True
  **and** its source is `forexfactory` or `file`; fixed windows never set it (6.5). The engine and the
  backtester compute it once per minute from the same event state as `exit_inputs`.
- Exactly one `Decision` per book per setup is written, when its outcome is final: `enter` (with `plan`)
  or `skip` (with the deciding code and sentence).
- `expire_pending`: a live market entry unfilled after 60 s -> skip `expired` "no trade within 60 s"; a
  retest limit unfilled after `retest_minutes` -> skip `expired` "no retest within 30 min" (counted as a
  missed trade). The engine calls it every second (6.21), the backtester at step 1b of every minute
  (6.18). Pending orders live in memory only: `drop_pending` on a clean shutdown journals each as skip
  `shutdown`; a crash loses them, and their trigger ids stay used.
- `note_skip`: journals a final skip Decision for something the caller decided not to evaluate (the
  engine's `replayed` decisions after downtime, 6.21); side, kind, score and trigger id come from
  `setup` when given. It does not use up the trigger id.
- `on_bar_1m`: `broker.check_bar` -> `exits.on_bar_close(now = bar.t + 60)` -> `broker.apply` for stop
  moves and flags at once -> close actions queued as `PendingOrder(kind="close")` for the next price.
  Then it follows recently stopped trades for `post_exit_h` (4 h) and stores the best favourable move
  after the exit, in R, as `meta.post_exit_mfe_r` of the stop-out (reports only).
- `on_late_bar`: `broker.check_bar(symbol, bar, ts, late=True)` (6.10) for a bar that arrived late; no
  exit evaluation, no partials.
- **Partials**: with `exits.partial_at` set, `open` gets `partial_px` = the setup's target (`"level"`;
  with open sky, `fill + s * partial_fallback_r * r_dist`) or `fill + s * partial_at * r_dist` (a number
  of R), and `partial_pct`.
- Used trigger ids are kept per book with their time (kv `trigger_ids:<book>`), re-armed after
  `trigger_ttl_h`, or by `rearm` once a 15m bar closes back past the id's level by `0.5 x ATR(15m)` (long
  id: `close < level - 0.5 x ATR`; short: `close > level + 0.5 x ATR`; the engine and the backtester call
  `rearm` for every book on each closed 15m bar), and pruned after 48 h.
- `ShadowBook`: every setup with a stop for the default basis (blocked or not, every kind) becomes a shadow
  trade, **one per trigger id** (an id shadowed within the last `trigger_ttl_h` is not shadowed again):
  base exits, no gate and no daily or portfolio limits, checked on closed 1m bars only (never ticks),
  live and in a backtest alike, through one store-less `PerpsPaperBroker` per open shadow trade, each
  starting with $10,000 so margin never refuses it. Its plan: leverage 1, margin = notional = $1,000,
  fill = the next price plus entry slippage (plus half the spread when known), taker fee, stop = the
  default-basis stop widened to the base floor measured from the fill, `planned_loss` as in `plan_trade`
  step 4; it is never rejected. Funding is settled (`settle_funding`), event slippage applies
  (`on_bar_1m(in_event)`), late bars are checked (`on_late_bar`). On close it records a `ShadowOutcome`:
  net R, exit reason, mfe/mae, the setup's blocker codes, score, components, features, and each book's
  **verdict**: the `passes_variant` code; else the `plan_trade` Reject code for that book (with its
  widened stop, at the decision price); else `""`. Portfolio limits are not part of the verdict.
  `features["books"]` = `{book: {"cost_r", "leverage", "cap"}}` for every book whose plan passed. Open
  shadow trades at shutdown are dropped, never recorded (an unfinished trade has no outcome).

### 6.12 store.py — data/perps.sqlite

```python
class StoreError(Exception): ...           # the file is not a perps store this code may use
class PerpsStore:
    def __init__(self, path: str | Path = ":memory:", readonly: bool = False)
    def open_position(self, pos: Position, fill: dict) -> None
    def update_position(self, pos: Position) -> None
    def close_position(self, trade: ClosedTrade, fill: dict, remaining: Position | None) -> None
    def positions(self, variant: str | None = None) -> list[Position]
    def trades(self, variant=None, since=None, until=None) -> list[ClosedTrade]      # pieces
    def update_trade_meta(self, trade_id: str, piece: int, meta: dict) -> None
    def realized(self, variant: str) -> float
    def record_funding(self, ts, variant, position_id, symbol, rate, payment, pos: Position) -> None
    def record_decision(self, d: Decision) -> None
    def decisions(self, since=None, variant=None, limit=500) -> list[Decision]
    def record_shadow(self, o: ShadowOutcome) -> None
    def shadow(self, since=None) -> list[ShadowOutcome]
    def record_equity(self, ts, variant, equity, realized, unrealized, open_positions) -> None
    def equity_series(self, variant: str, since: float | None = None) -> list[tuple[float, float]]
    def record_ctx(self, ctx: MarketCtx) -> None                 # one sample per symbol per minute
    def ctx_series(self, symbol: str, since: float) -> list[MarketCtx]
    def record_settlement(self, symbol, ts, rate, interval_h, source, estimated: bool) -> None
    def settlements(self, symbol: str, since: float) -> list[tuple[float, float, float]]
    def save_bars(self, symbol: str, tf: str, bars: Sequence[Bar]) -> None
    def bars(self, symbol: str, tf: str, since: float | None = None, src: str | None = None) -> list[Bar]
    def set_feed_status(self, st: FeedStatus) -> None
    def feed_statuses(self) -> list[FeedStatus]
    def put(self, key: str, value) -> None                       # JSON
    def get(self, key: str, default=None)
    def put_many(self, items: Mapping[str, object]) -> None      # one transaction
    def prune(self, now: float, retention_days: dict, batch: int = 5000) -> int   # call until it returns 0
    def close(self) -> None
```

- WAL, `synchronous=NORMAL`. **Schema version**: a new (empty) file gets the schema and `PRAGMA
  user_version = 2`; a file at version 2 opens as it is; any other file (another version, foreign
  tables, a `data/perps.sqlite` left by an earlier tester) raises `StoreError` naming the path and is
  never altered. The engine stops with that message instead of trading on a store it does not
  understand. Writer connections use `isolation_level=None` with explicit `BEGIN IMMEDIATE ... COMMIT` per state
  change, never held across an `await`, and `busy_timeout` 250 ms. Readonly opens use
  `Path.resolve().as_uri() + "?mode=ro"`, timeout <= 3 s, never create the file and never run writing
  pragmas. The backtester never opens `data/perps.sqlite` for writing.
- Positions are stored as JSON of the dataclass; unknown keys are ignored and missing keys take the
  dataclass default (then `__post_init__` fills `qty0` and the water marks). Setups inside decisions and
  shadow rows are stored as JSON digests, not objects.
- Tables: `positions(id PK, variant, symbol, data, updated_at)`, `trades(id, piece, variant, symbol,
  closed_at, ..., data, PK(id, piece))`, `fills(id PK, position_id, ...)`, `decisions`, `shadow`,
  `equity`, `funding`, `settlements`, `ctx`, `bars(symbol, tf, t, src, o, h, l, c, v, buy_v, n, PK(symbol,
  tf, t))` (a save replaces the row), `feed_status(source, kind, PK)`, `kv`.
- Indexes: `trades(variant, closed_at)`, `decisions(ts)`, `decisions(variant, ts)`, `equity(variant, ts)`,
  `fills(position_id)`, `funding(position_id)`, `shadow(ts)`.
- Retention (`prune`, in batches with the caller yielding between batches, then
  `wal_checkpoint(PASSIVE)`), from `pcfg["retention_days"]`: decisions 90 days, 1m bars and ctx samples
  120 days (enough for a parity replay), other bars, fills, equity, funding, settlements and shadow 400
  days. Positions, trades and **1d bars** are never pruned (the weekly and monthly trends are built from
  up to 800 daily bars).
- The engine keeps `kv perps_last_bar` = `{symbol: t of the last 1m bar every book processed}`, written
  in its own transaction after every book (and the shadow) has processed that bar. A crash between the
  books' writes and this one replays the bar on restart, and the replay changes nothing: `checked_t`
  and `funding_ts` (6.10) make each book skip what it already did.

### 6.13 stats.py

```python
def positions_from_pieces(trades: Sequence[ClosedTrade]) -> list[ClosedTrade]   # one combined row (piece 0) per position id
def summarize(trades: Sequence[ClosedTrade], starting_equity: float, tz: str,
              equity_series: Sequence[tuple[float, float]] | None = None) -> dict
def bootstrap_ci(trades: Sequence[ClosedTrade], level: float = 0.95, n: int = 2000, seed: int = 7) -> tuple[float, float] | None
def attribution(outcomes: Sequence[ShadowOutcome]) -> dict
def compare(book: Sequence[ClosedTrade], base: Sequence[ClosedTrade], level: float = 0.95) -> dict
def verdict(summary: dict) -> str            # "too early to tell" | "judged"
def equity_curve(trades: Sequence[ClosedTrade], starting_equity: float) -> list[tuple[float, float]]
def slippage_stress(trades: Sequence[ClosedTrade], costs: dict,
                    mults: Sequence[float] = (1.5, 2.0)) -> dict[float, float]   # mult -> net
EXIT_BOOKS = frozenset({"stop5m", "retest", "no_be", "quick", "ride", "scale", "flat_events"})
```

- `slippage_stress`: the net if slippage were `mult` times the model, `net - (mult - 1) x slip_usd`,
  where each piece's modelled slippage is `qty x entry x (entry_slippage_bps + exit_bps) / 1e4` with
  `exit_bps` = `stop_slippage_bps` for a stop reason (`STOP_REASONS`), `entry_slippage_bps` for a
  market close (`time, event, risk_off, end_of_data`), 0 for a partial (maker) or a liquidation; the
  entry part counts once per position, on its first piece. A pure function: no re-run needed.

- A "trade" is a position (all its pieces): `summarize` combines pieces first. Keys: `trades, wins,
  losses, scratches, win_rate` (wins / (wins + losses)), `net, gross, fees, funding, avg_win, avg_loss,
  profit_factor` (None without losses), `expectancy, expectancy_r, expectancy_r_se, expectancy_r_ci`
  (bootstrap), `max_drawdown, max_drawdown_pct` (from the mark-to-market equity series when given, else
  from closed trades with `drawdown_basis: "closed"`), `best, worst, worst_r, n_worse_1_25r,
  longest_losing_streak, avg_hold_h, liquidations, cost_r` (mean `cost_usd / r_usd` from `meta`),
  `gross_bps, cost_bps` (per position, as a share of notional), `by_reason` `{code: {n, net, avg_r}}`
  (each piece under its own code; `end_of_data` apart from `time`), `by_symbol, by_side, by_kind,
  by_hour` (local hour of entry), `by_weekday, weekend, by_score_bucket` (10 points wide),
  `post_exit_mfe_r` (median over stop-outs that have it), `viable` (`gross_bps >= 2 x cost_bps`: the
  edge before costs is at least twice the costs, so a little more slippage does not erase it; None
  without trades), `concentration` (`{"symbol", "share"}`: the symbol with the largest share of the
  positive per-symbol net, None when no symbol made money) and `concentrated` (`share > 0.6`: one
  market carries the result), `verdict`. Empty input gives zeros and None ratios, never an exception.
- `bootstrap_ci`: a block bootstrap of `expectancy_r` that resamples whole UTC days (positions cluster in
  time and across correlated symbols), `n` resamples with a fixed seed; None below 10 positions.
- `attribution` (from shadow outcomes) returns `{"blockers", "books", "score_buckets", "kinds",
  "features", "costs"}`:
  - `blockers`: `{code: {"removed", "removed_losses", "removed_mean_r", "kept", "kept_mean_r"}}` (removed
    = outcomes carrying that code, kept = the rest);
  - `books`: `{book: {"removed", "removed_losses", "removed_mean_r", "kept", "kept_mean_r", "by_code":
    {code: n}}}` from each book's verdict (`""` = kept);
  - `score_buckets` (10 points wide) and `kinds`: `{key: {"n", "mean_r"}}`;
  - `features`: `{name: {bucket: {"n", "mean_r"}}}` for `news_count_1h` (0, 1-2, 3+),
    `news_sentiment_1h` (below -0.2, -0.2 to 0.2, above 0.2), `fed_cut_next` (below 0.3, 0.3-0.7, above
    0.7) and `fed_cut_d24h` (below -0.05, -0.05 to 0.05, above 0.05); a None value goes to `unknown`;
  - `costs`: `{symbol: {stop_bucket: {"n", "mean_cost_r"}}}` from the base book's plan in
    `features["books"]["base"]`, by the base stop distance (below 0.6%, 0.6-1.35%, 1.35-2.85%, wider:
    the leverage bands of 6.8).
  The desk ranks filters only for a code or book with at least 100 removed setups including at least 30
  losses; below that it prints "too early to rank filters".
- `compare` pairs positions by trigger id and returns `{"shared": {"n", "mean_diff_r", "mean_diff_usd",
  "ci", "level"}, "base_only": {"n", "mean_r", "ci"}, "book_only": {"n", "mean_r", "ci"}}` (`ci` from
  `bootstrap_ci`, None below 10). An exit book (`EXIT_BOOKS`: same entries, different management) is
  judged on `shared`; a filter or sizing book (`loose, score70, score80, confirm, night, fixed10,
  conviction`) on `base_only` against `book_only`: the trades it refused versus the trades only it took.
- `verdict`: "too early to tell" while `trades < 100` or `losses < 30` (section 7), else "judged".

### 6.14 feeds/ — market data

```python
# base.py (frozen foundation, light imports only)
KINDS = frozenset({"candles", "trades", "ctx", "book", "liquidations", "funding"})
EARLIEST_TS = 1_500_000_000.0; MAX_FUTURE_S = 300.0; MAX_DETAIL = 200
OnTrade = Callable[[str, Trade], None]; OnLiquidation = Callable[[Liquidation], None]
class FeedError(Exception)                      # a source cannot continue (the hub backs off and retries)
class Blocked(FeedError)                        # the venue refuses this region (HTTP 451, CloudFront 403, ...)
class RateLimited(FeedError):
    def __init__(self, message: str, retry_after: float | None = None)
def classify_http(status: int, body: str = "") -> str     # "ok" | "blocked" | "rate_limited" | "error"
def raise_for(resp: httpx.Response, source: str) -> None  # raises Blocked / RateLimited / FeedError
class WS(Protocol):
    async def send(self, msg: str) -> None
    async def recv(self) -> str | bytes
Connect = Callable[[str], AsyncContextManager[WS]]
def default_connect(url: str) -> AsyncContextManager[WS]  # websockets.connect, imported lazily
class Source(Protocol):
    name: str
    kinds: frozenset[str]                       # subset of KINDS
    async def candles(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]
    async def ctx(self, symbols: Sequence[str]) -> dict[str, MarketCtx]
    async def book(self, symbol: str) -> BookSnapshot
    async def funding_history(self, symbol: str, start: float, end: float) -> list[tuple[float, float, float]]
    async def stream_trades(self, symbols, on_trade: OnTrade) -> None       # until cancelled; never returns
    async def stream_liquidations(self, symbols, on_liq: OnLiquidation) -> None
class BaseSource:                               # venue modules subclass it
    def __init__(self, http: httpx.AsyncClient, connect: Connect | None = None, clock=time.time)
    dropped: dict[str, int]                     # kind -> malformed rows skipped
    def drop(self, kind: str, n: int = 1) -> None
def num(v) -> float | None; def pos(v) -> float | None; def nonneg(v) -> float | None
def ts_seconds(v) -> float | None               # seconds or milliseconds -> seconds
def sane_ts(ts: float | None, now: float) -> bool   # EARLIEST_TS <= ts <= now + MAX_FUTURE_S
def clean_text(v, limit: int = MAX_DETAIL) -> str   # control characters stripped, length-limited
def valid_bar(bar: Bar) -> bool
def ws_error(exc: BaseException, source: str) -> FeedError
# venue modules: hyperliquid.py, binance.py, bybit.py, okx.py
class HyperliquidSource(BaseSource):            # likewise BinanceSource, BybitSource, OkxSource
    def __init__(self, http, connect=None, clock=time.time, *, silence_s: float = 60.0, **venue_options)
    rest_reach_s: float                         # how far back its REST serves 1m bars
# hub.py
class FeedSink(Protocol):                                           # implemented by PerpsEngine
    def on_trade(self, symbol: str, trade: Trade, recv_ts: float) -> None
    def on_ctx(self, ctx: MarketCtx) -> None
    def on_book(self, book: BookSnapshot) -> None
    def on_liquidation(self, liq: Liquidation) -> None
    def on_bars(self, symbol: str, tf: str, bars: list[Bar], replayed: bool) -> None
    def on_empty(self, symbol: str, start: int, end: int) -> None                # minutes with no trades
    def on_gap_lost(self, symbol: str, start: int, end: int) -> None             # can never be backfilled
    def on_venue(self, venue: str, reason: str) -> None
class FeedHub:
    def __init__(self, pcfg: dict, http: httpx.AsyncClient, sink: FeedSink | None = None, *,
                 clock=time.time, connect: Connect | None = None, sleep=asyncio.sleep, sources=None)
    def bind(self, sink: FeedSink) -> None
    async def choose_venue(self) -> str | None
    venue: str | None
    async def backfill(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]
    async def funding_history(self, symbol: str, start: float, end: float) -> list[tuple[float, float, float]]
    async def run(self, symbols: Sequence[str]) -> None             # never raises except CancelledError
    def status(self) -> list[FeedStatus]
    def liq_sources(self) -> dict[str, float]                       # source -> connected since
```

- A kind a source does not list raises `NotImplementedError` and the hub never asks for it. Sources call
  back with canonical symbols (`BTC`, `ETH`, `SOL`). Symbols per venue: Hyperliquid `BTC`, Binance and
  Bybit `BTCUSDT`, OKX `BTC-USDT-SWAP`. The hub imports the venue classes lazily (`HyperliquidSource`,
  `BinanceSource`, `BybitSource`, `OkxSource`), so importing the hub needs no network library.
- Every stream sends the venue's ping on its schedule and treats `silence_s` (60 s) without any message as
  a dead connection: `recv` is wrapped in a timeout that raises `FeedError`, and the hub reconnects.
  Constructor options beyond `http, connect, clock` are keyword-only. `rest_reach_s`: Hyperliquid 5000
  minutes (`candleSnapshot` serves the latest 5000 bars), Binance 30 days (the practical paging limit we
  use), 0 for liquidation-only sources.
- **Venue**: `choose_venue` probes `sources.bars` in order with a small candles request; the first that
  answers becomes the bar venue for every symbol (default order binance, hyperliquid: Binance candles
  carry taker-buy volume and match the backtest data; from a US region Binance answers HTTP 451 and
  Hyperliquid is used). Candles, trades, ctx, book and funding history all come from the bar venue; there
  is no cross-venue fallback for them. When the venue's trade stream and REST both fail for
  `venue_failover_s` (300 s), the hub moves to the next venue and calls `sink.on_venue`. **Venue switch
  contract** (the engine, 6.21): it builds a new `BarStore(symbols, venue=new)`, a new `VolumeBaseline`
  and a fresh `InputState(venue=new)`; it seeds them from `store.bars(src=new)` plus REST up to a new
  seam (6.1), so no bar of the old venue ever mixes with the new one; `venue_switch` stays in `stale`
  (entries blocked) until the new store is ready (section 5); open positions keep being managed on the
  new venue's prices and are tagged `meta.venue_switch`.
- A source that raises `Blocked` is skipped for `blocked_retry_hours` and its status reads "blocked in
  this region (HTTP 451)". Errors back off exponentially (1 s doubling to 60 s). Rate limits back off at
  least 30 s.
- **Trades and gaps**: one stream for all symbols on the bar venue. The hub tracks the last trade time per
  symbol. On every reconnect (however short), and whenever a trade arrives one or more whole minutes after
  the previous one, it buffers new trades, backfills 1m bars from REST from the minute of the last trade
  it delivered (inclusive) to the current minute (exclusive), delivers them in order through
  `sink.on_bars(symbol, "1m", bars, replayed=True)`, reports minutes the REST range covered without a bar
  through `sink.on_empty(symbol, start, end)` (the engine calls `BarStore.clear_gap`), then releases the
  buffered trades in order. The backfill is retried with backoff for up to `gap_buffer_s` (120 s); if it
  still fails, the buffer is released, the gap stays recorded in the BarStore, and entries stay blocked
  until the gap is 60 minutes old (6.6). A stream that delivers no message for `silence_s` is treated as
  dead and reconnected. While a symbol's stream is down, `status()` reports its trades kind not ok, and
  the engine does not flush that symbol.
- **Failed ranges are retried, and late bars still count.** The hub keeps each range it could not
  backfill and retries it every 60 s while the range's start is within `min(rest_reach_s, 24 h)`. Bars
  that arrive this way are older than the last closed 1m bar: the hub delivers them through
  `sink.on_bars(symbol, "1m", bars, replayed=True)` and the engine treats every bar at or before its
  last processed minute as **late**: it saves the bar, leaves the BarStore as it is (its derived bars
  already closed; the gap record stays until it ages out), and passes it to every Book's
  `on_late_bar` and the shadow's, so a stop that was hit inside the hole is still taken (6.10, worst
  case). Minutes the retry shows empty go through `on_empty` as usual. A range that leaves that window
  unfilled is reported once through `sink.on_gap_lost`; the engine closes every book's open position on
  that symbol opened before the range ended, at the worse of its stop fill and the next price (what
  happened inside the hole is unknown, so the worst case is assumed), with reason `risk_off` and
  `meta.gap_unreplayable = True` (a paper result that can no longer be checked is not kept open), and
  health lists the range. A venue switch reports the old venue's open ranges this way at once (the new
  venue's bars never fill another venue's hole).
- `sink.on_trade(symbol, trade, recv_ts)` passes the receive time so the BarStore can measure skew.
- Polls: ctx every 15 s (one call for all symbols where the venue allows), book every 10 s.
- **Seeding** (the engine, through `backfill`, which serves the venue's native intervals 1m, 5m, 15m, 30m,
  1h, 4h and 1d only): with the seam U (6.1), 5m, 15m, 30m, 1h, 4h and 1d bars with `tf_end <= U`,
  enough for section 5 plus 10% (5m: 7000 bars, about 24 days, so the volume baseline starts with its
  weekday slots full and its weekend slots usable: every seeded 5m bar is added to it in order through
  `rolling_volume`; 1d: 800 bars); the engine makes 10m with `bars.resample(5m)`, and `seed("1d")`
  builds and closes 1w and 1M itself (6.1; 1w and 1M are never seeded directly); then the 1m bars from U
  to now go through `on_bar_1m`, and each 5m bar they close feeds the baseline. Paging as the venue
  requires.
- **Liquidations**: every configured liquidation source runs at once (Binance `!forceOrder@arr`, Bybit
  `allLiquidation.<SYM>`, OKX `liquidation-orders` SWAP). Binance sends at most one liquidation per symbol
  per second, so its totals are a floor; reports say so. From a US VM none of them may connect; then `liq`
  is `{}`, the cascade guard runs on price shock alone, and health says "liquidations unavailable:
  price-shock guard only".
- Validate every field (finite, positive prices and sizes, sane timestamps); drop bad rows and count
  them. One bad message never kills a stream.
- **Hyperliquid**: `POST https://api.hyperliquid.xyz/info` with `candleSnapshot` (at most 5000 bars;
  intervals 1m 5m 15m 30m 1h 4h 1d 1w 1M; no taker-buy volume: `buy_v=None`), `metaAndAssetCtxs` (mark
  `markPx`, oracle `oraclePx`, `midPx`, hourly `funding`, `openInterest`, `dayNtlVlm`, index-aligned with
  `universe`), `l2Book` (with `nSigFigs` chosen so 20 levels span at least +-0.5% of price; VERIFY),
  `fundingHistory` (`coin`, `startTime` ms). WebSocket `wss://api.hyperliquid.xyz/ws`, subscribe
  `{"method":"subscribe","subscription":{"type":"trades","coin":"BTC"}}`, messages
  `{"channel":"trades","data":[{"coin","side","px","sz","time",...}]}`; `side` "B" = taker bought, "A" =
  taker sold (VERIFY against live data); send `{"method":"ping"}` every 30 s. Ignore `users`, `hash` and
  `tid`.
- **Binance USD-M**: `https://fapi.binance.com` `/fapi/v1/klines` (index 9 = taker-buy base volume),
  `/fapi/v1/premiumIndex` (`markPrice`, `indexPrice`, `lastFundingRate` = the rate accruing now,
  `nextFundingTime`), `/fapi/v1/openInterest`, `/fapi/v1/depth`, `/fapi/v1/fundingRate` (history),
  `/fapi/v1/fundingInfo` (interval when not 8 h); WebSocket
  `wss://fstream.binance.com/stream?streams=btcusdt@aggTrade/...` (`m` true = buyer was maker = taker
  sold), liquidations `wss://fstream.binance.com/ws/!forceOrder@arr` (`o.S == "SELL"` = a long was
  liquidated). HTTP 451 = blocked.
- **Bybit v5**: `wss://stream.bybit.com/v5/public/linear`,
  `{"op":"subscribe","args":["allLiquidation.BTCUSDT"]}`; rows `{"T","s","S","v","p"}`; `S == "Buy"` = a
  long was liquidated (VERIFY). Ping `{"op":"ping"}` every 20 s. HTTP 403 from CloudFront = blocked.
- **OKX v5**: `wss://ws.okx.com:8443/ws/v5/public`,
  `{"op":"subscribe","args":[{"channel":"liquidation-orders","instType":"SWAP"}]}`; keep `instId` in
  `BTC-USDT-SWAP, ETH-USDT-SWAP, SOL-USDT-SWAP`; `details[].posSide` (or `side == "sell"` in net mode)
  gives the liquidated side; `sz` is contracts (BTC 0.01, ETH 0.1, SOL 1 per contract). Send `"ping"` text
  every 25 s.
- **Funding settlement** (engine): settle at UTC multiples of the bar venue's `funding_interval_h` using
  the latest `funding_rate` seen before the settlement time; when that ctx is older than
  `stale_after_s.ctx`, the last known rate with `meta.funding_estimated`. The settled rate is stored
  (`settlements`) and becomes `funding_8h`.
- Tests use trimmed JSON fixtures (rule 7) and `httpx.MockTransport`; WebSockets go through an injected
  `connect`. No real network.

### 6.15 news.py and polymarket.py — data/perps-intel.sqlite (observation first)

```python
class NewsMonitor:
    def __init__(self, ncfg: dict, http: httpx.AsyncClient | None, path: str | Path,
                 clock=time.time, sleep=asyncio.sleep)
    async def poll_calendar(self) -> int
    async def poll_headlines(self) -> int
    async def run(self) -> None
    def upcoming(self, now: float, hours: float = 24) -> list[dict] | None    # None = unknown, [] = none
    def features(self, symbol: str, now: float) -> dict                       # Snapshot.news or {}
    def recent(self, n: int = 5, since: float | None = None) -> list[dict]
    def status(self) -> list[FeedStatus]
class PolymarketWatch:
    def __init__(self, pmcfg: dict, http: httpx.AsyncClient | None, path: str | Path,
                 clock=time.time, sleep=asyncio.sleep)
    async def poll(self) -> int
    async def run(self) -> None
    def features(self, now: float) -> dict                                     # Snapshot.polymarket or {}
    def top(self, now: float, n: int = 4) -> list[dict]
    def status(self) -> list[FeedStatus]
```

- The section passed in carries `stale_after_s` (and, for news, `after_min`); the engine builds it as
  `{**pcfg["news"], "stale_after_s": pcfg["stale_after_s"], "after_min": max(after minutes over
  events.windows_min)}` (90 at the defaults), and `{**pcfg["polymarket"], "stale_after_s": ...}` for
  polymarket. `http=None` opens the file read-only and never polls (desk, `perps status`). Both classes
  share the file in WAL mode, one connection per class, and follow the 6.12 connection rules (explicit
  `BEGIN IMMEDIATE ... COMMIT` per write, never held across an `await`, `busy_timeout` 250 ms;
  read-only opens by URI with `mode=ro` that never create the file or run writing pragmas; a new file
  gets `user_version = 1`, a file at another version raises `StoreError`).
- Calendar: Forex Factory weekly JSON (`title, country, date` ISO with offset, `impact, forecast,
  previous`). Keep `country == "USD"` and `impact == "High"`; store `kind = events.classify(title)`.
- `upcoming(now, hours)` returns the stored events with `now - 60 x after_min <= ts <= now + 3600 x
  hours`, oldest first, as `{"title", "ts", "impact", "kind"}` (the lower bound keeps an event whose
  after-window still covers `now`, so `EventCalendar` sees that it is inside the window). It returns
  **None, never `[]`**, when the calendar was never fetched, could not be read, or its last successful
  poll is older than `stale_after_s["calendar"]` on the monitor's own clock; `[]` means fresh with
  nothing in range. `NewsMonitor` has no event state of its own: `EventCalendar.state(now,
  upcoming(now))` is the only place windows are applied (6.5).
- `features(symbol, now)` returns `{}` when headlines are unavailable or stale, else `{"count_1h"` (headlines
  naming the asset first seen in the last hour), `"sentiment_1h"` (their mean sentiment, None when
  there are none), `"security_alert"` (bool, below), `"top"` (the newest of them as `{"title",
  "first_seen", "categories"}`, or None)`}`.
- Headlines: the configured RSS/Atom feeds, parsed with `defusedxml.ElementTree` only. Each item's
  `first_seen` is when we first saw it (the publisher's date is kept separately and never used for
  decisions); dedupe by a hash of guid, else link, else title. Tags: assets (`BTC|bitcoin`,
  `ETH|ethereum|ether`, `SOL|solana`, word-bounded, case-insensitive) and categories (`regulation, etf,
  security, macro, market, listing`); a small lexicon gives sentiment -1..1. `security_alert` = a
  security-category headline naming the asset in the last 30 minutes.
- Polymarket: `GET {url}?active=true&closed=false&order=volume24hr&ascending=false&limit=200`. `outcomes`
  and `outcomePrices` arrive as JSON-encoded strings; parse defensively. Keep markets whose question
  matches a group's keywords (case-insensitive, on the space-padded question), at most `keep_per_group`
  per group by 24h volume; markets ending within 24 hours are excluded from the `btc`, `eth` and `sol`
  groups (they are priced off the spot price and confirm nothing). Snapshot every poll; `d1h`/`d24h` are
  changes of the first outcome's price. `fed_cut_next`: the price of the soonest-ending fed market whose
  question contains "cut" or "decrease" (None if none); `fed_cut_d24h`: that market's `d24h`.
  `features(now)` returns `{}` when stale or never polled, else one list per group (`[{"question",
  "price", "d1h", "d24h", "volume_24h", "end_ts"}]`, at most `keep_per_group`) plus `"fed_cut_next"` and
  `"fed_cut_d24h"`.
- Retention: headlines at most `max_items`, calendar rows 30 days, Polymarket snapshots 7 days.
- Observation only: news and Polymarket go into `Decision.features` and the shadow outcomes, and
  attribution reports their buckets. `news_guard: enforce` (or any Polymarket rule) needs at least 100
  shadow trades showing a difference larger than two standard errors first.
- All text from feeds is untrusted: length-limit it (titles and questions <= 200 characters), strip
  control characters, and never treat it as instructions or markup.

### 6.16 history.py

```python
BASE = "https://data.binance.vision/data/futures/um"
class HistoryError(RuntimeError)                 # a download problem worth stopping for
class DownloadResult(list):                      # the paths on disk, in request order, plus:
    fetched: list[Path]; present: list[Path]     # downloaded now / already there and verified
    missing: list[str]; failed: list[str]        # not published yet (404) / checksum mismatch (relative paths)
class ReadResult(list):                          # rows sorted by time, one per time, plus:
    files: int; bad_files: int; malformed: int; duplicates: int
def pair(symbol: str) -> str
def kline_files(symbol, tf, start: date, end: date) -> list[tuple[str, str]]
def metrics_files(symbol, start, end) -> list[tuple[str, str]]
def funding_files(symbol, start, end) -> list[tuple[str, str]]
def backtest_files(symbol, start: date, end: date, warmup_days: int) -> list[tuple[str, str]]
async def download(files, dest: Path, http, verify: bool = True) -> DownloadResult
def read_klines(paths) -> ReadResult                          # of Bar
def iter_klines(paths) -> Iterator[Bar]                       # streaming, time order, de-duplicated
def read_metrics(paths) -> ReadResult                         # of (known_at = row time + 300 s, open interest base)
def read_funding(paths) -> ReadResult                         # of (ts, rate, interval_h)
```

- Klines carry `src="binance"`.
- `backtest_files`: 1m klines for `[start - 2 days, end]`; 5m, 15m, 30m, 1h and 4h klines for `[start -
  warmup_days, start)`; 1d klines from `start - 1700 days` (or the listing date) to `end`; metrics and
  funding for `[start - warmup_days, end]`.
- `read_metrics` returns the time each row became known: its `create_time` plus 300 seconds (one period
  later), unless a test against `/futures/data/openInterestHist` proves the stamp is the snapshot instant
  (VERIFY).
- `iter_klines` reads the zips one at a time and yields bars in time order across files (files sorted by
  period), skipping duplicates; nothing larger than one file's rows is held.

### 6.17 charts.py

```python
def desk_chart(bars: dict[str, list[Bar]], trades: Sequence[ClosedTrade], positions: Sequence[Position],
               equity: dict[str, list[tuple[float, float]]], now: float, tz: str, title: str, *,
               hours: float | None = None, equity_days: float = 7.0) -> bytes | None
def equity_chart(series: dict[str, list[tuple[float, float]]], title: str, tz: str) -> bytes | None
```

matplotlib `Figure` + Agg canvas only, never pyplot, imported lazily; None when matplotlib is missing or
there is nothing to draw. Dark, legible on a phone (portrait, about 1280 x 1600 px): one panel per symbol
with the last `hours` (default `report.chart_hours`) of the candles passed, EMA20/EMA50, entries (▲ long
/ ▼ short) and exits (✕, green win / red loss), dashed lines for open positions' entry and stop; a
bottom panel with every book's equity over the last `equity_days`. Pacific time on the axis. The desk
passes `hours = chart_hours`, the `base` book's trades and positions only, and the `chart_tf` bars since
`now - 3600 x chart_hours - 250 x TF_SECONDS[chart_tf]` (the extra bars warm the EMAs).

### 6.18 backtest.py

```python
@dataclass
class BacktestData:
    symbol: str
    bars_1m: Callable[[], Iterator[Bar]]          # streams 1m bars (time order)
    seeds: dict[str, list[Bar]]                   # tf -> closed bars that end at or before replay start
    oi: list[tuple[float, float]] = ...           # (known_at, open interest)
    funding: list[tuple[float, float, float]] = ...
def load_data(dir: Path, symbols, start: float, end: float, warmup_days: int) -> dict[str, BacktestData]
class Backtester:
    def __init__(self, pcfg: dict, data: dict[str, BacktestData], books: list[str] | None = None,
                 start: float | None = None, end: float | None = None, calendar: list[dict] | None = None,
                 check: bool = False)
    def run(self) -> BacktestResult
def parity(pcfg: dict, store_path: Path, start: float, end: float,
           out: Path | None = None) -> dict          # replay recorded live data, diff the journal
@dataclass
class BacktestResult:
    trades: dict[str, list[ClosedTrade]]
    summary: dict[str, dict]
    equity: dict[str, list[tuple[float, float]]]     # mark-to-market, 5-minute samples
    skips: dict[str, dict[str, int]]                 # per book: skip code -> count
    shadow: list[ShadowOutcome]
    attribution: dict
    meta: dict                                       # venue, coverage, readiness, settings, inputs lacking, events source
def write_report(result: BacktestResult, out: Path) -> list[Path]   # summary.json, report.md, equity.png
```

- **Seeding without look-ahead**: the seam U is 00:00 UTC one day before the first replayed day. `seeds[tf]`
  holds only bars with `tf_end(t, tf) <= U`, for 5m, 15m, 30m, 1h, 4h and 1d from that timeframe's own
  files (there are no `1w` or `1M` keys: `seed("1d")` builds and closes them, 6.1); 10m =
  `resample(5m)`. The Backtester asserts this and raises otherwise. Every bar after U comes from the 1m
  derivation chain. The seeded 5m bars feed the volume baseline in order (`rolling_volume`, as live,
  6.14). The 1m bars of `[U, start)` warm the BarStore and the volume baseline only: no fills, exits or
  decisions.
- **Missing minutes**: a minute absent from a complete daily 1m file (the file exists and was verified)
  had no trades on the venue: the backtester calls `BarStore.clear_gap` for it, as the live hub does
  after a REST backfill. A missing or failed file leaves a real gap (and entries blocked for 60 minutes),
  listed in `meta`.
- **Replay**, minute by minute from `start`, the symbols merged by time (`heapq.merge`); for each minute T,
  per symbol in config order:
  1. Funding settlements with time <= T apply to positions opened before them (rate from the history,
     mark = the previous close), in every book and in the shadow run.
  1b. Every book: `expire_pending(T)` (a retest limit whose `expires_at <= T` is journaled `expired` and
     never fills at T).
  2. Every book and the shadow run: `fill_pending(symbol, bar.o, T, bar=bar)`.
  3. `BarStore.on_bar_1m(bar)`; each closed 5m bar adds its `rolling_volume` sample to the volume
     baseline; each closed 15m bar runs every book's `rearm`.
  4. The event state for this bar is `EventCalendar.state(T + 60, None)` (the file, else fixed windows:
     the backtest has no live calendar); `xin = exit_inputs(...)` with it (event fields only from the
     file, 6.6) and `in_event` likewise (6.11); every book: `on_bar_1m(symbol, bar, xin, in_event)`; the
     shadow run likewise.
  5. After every symbol of minute T: at `now = T + 60`, for each symbol whose decision bar just closed:
     `snapshot_inputs` (the backtest InputState of 6.6 rule 7) -> `build_snapshot` -> `Strategy.evaluate`;
     then `decide_all` and `ShadowBook.consider`.
  6. At the end, open positions close at the last close with reason `end_of_data`; open shadow trades are
     dropped.
- **No-look-ahead check** (in tests, and with `check=True`): at every decision, for every (symbol, tf),
  `tf_end(last closed bar) <= now`; the OI used has `known_at <= now`; the funding rate used has a
  settlement time <= now.
- **Streaming and memory**: nothing larger than the bounded BarStore is kept; target RSS <= 150 MB for a
  year of three symbols. Indicators are computed once per (symbol, tf, bar close) and shared.
- **Where it runs**: off the VM. The CLI refuses when `MemTotal < backtest.min_mem_gib` unless `--force`,
  and then runs at `nice 19`. It never runs inside the perps service container.
- `meta` lists the venue, the bars and indicators each symbol had at the first decision, OI and funding
  coverage (each coverage segment reported separately), readiness at the start, the event source (`file`
  or `fixed_windows`) and the number of events covered, the gaps left by missing files, and the inputs
  the backtest lacks compared with live (news, book, liquidations, Polymarket).
- `write_report`: `report.md` opens with the period, the venue and the events line: "events: file
  us_events.csv (N events)" or "events: fixed windows (entries only), event exits off: no calendar". Every
  book shows R first (expectancy R with its interval, then dollars), its verdict, `viable`, the symbol
  concentration, and the net at 1.5x and 2x the modelled slippage (`stats.slippage_stress`, 6.13), so a
  result that only survives the assumed costs is visible as such. Then the filter attribution and the
  book comparisons (6.13).
- `parity`: replays the recorded live 1m bars, ctx samples and settlements of `data/perps.sqlite` (opened
  read-only and copied first) through the Backtester and diffs its decisions against the live journal by
  `(book, trigger_id, action)`. It seeds from `store.bars(src=venue)` with the same seam rule as live;
  when the stored bars cannot make every timeframe ready at the seam, it returns `{"status":
  "insufficient_seeds", "missing": [...]}` instead of a misleading agreement rate. Target: 100% agreement
  apart from the listed live-only inputs. With `out` (the CLI passes `data/perps-parity.json`), it writes
  the result atomically (a temporary file in the same directory, then `os.replace`). The desk shows the
  last agreement rate from that file.

### 6.19 ctmc/alerts.py

```python
def fetch_movers(client: httpx.Client, watchlist: dict[str, str]) -> list[dict]
def mover_alerts(movers: list[dict], perps_market: dict[str, dict], state: dict, now: float,
                 acfg: dict) -> tuple[list[str], dict]                       # pure: alert texts, new state
def trade_alert(kind: str, book: str, item: Position | ClosedTrade) -> str  # "open" | "close"
def deliver_text(text: str, client: httpx.Client, env=os.environ) -> bool
```

- `fetch_movers`: one GET `https://api.dexscreener.com/tokens/v1/solana/{mint,mint,...}` (at most 30 mints
  per call). For each watchlist symbol keep the pair whose `baseToken.address` is that mint with the
  highest `liquidity.usd`; return `{"symbol", "mint", "price", "h1", "h24", "liquidity_usd", "url"}` with
  `h1`/`h24` in **percent** from `priceChange`. A symbol without a pair, or a failed call, yields None
  values (never 0).
- `mover_alerts` (pure): a meme alerts when `|h1| >= meme_h1_pct` or `|h24| >= meme_h24_pct`; a perps
  symbol when `|chg_1h| * 100 >= perps_h1_pct` (`perps_health.market` values are fractions). Dedupe key
  `symbol:up|down`; a key inside `cooldown_h` of its last alert is skipped; the hour's total is capped at
  `max_per_hour`. `state` is JSON-able and kept in kv (`alert_state`). Text, for example: `🚀 FARTCOIN
  +10.4% in 1h · $1.23 · 24h +18.0% · not held`.
- `trade_alert`: `🟢 LONG SOL 10x · base · entry 187.42 · stop 184.90 (-$9.80) · liq 170.10` and `✅ CLOSED
  SOL long +$18.40 (+1.9R) · trailing stop · held 2h10m` (from the combined position row). HTML-escaped.
- `deliver_text`: the same owner-only checks as the desk (owner id numeric and equal to the chat id,
  `getChat` says private and the id matches), one `sendMessage`, one honoured `retry_after` (at most 30 s).
  Returns False on failure (logged, never raised, never retried in a loop).
- No matplotlib and no meme imports in this module.

### 6.20 ctmc/desk.py and ctmc/checkin.py — the desk report

```python
@dataclass
class DeskReport:
    parts: list[str]         # Telegram HTML messages in order, each <= 4000 characters
    caption: str             # HTML caption for the chart, <= 1000 characters
    chart: bytes | None
    plain: str               # tag-free preview
    healthy: bool            # meme runner heartbeat fresh (unchanged meaning)
    perps_healthy: bool      # perps_health.paper is true and 0 <= now - ts <= 45
    complete: bool           # the separate Jupiter study finished (unchanged meaning)
def build(root: Path, now: float, cfg: dict, *, movers: list[dict] | None = None, vm: dict | None = None) -> DeskReport
def deliver(report: DeskReport, client: httpx.Client, env=os.environ) -> bool
def vm_stats(root: Path) -> dict          # /proc load, memory, uptime; disk of the data volume
```

- `build` never uses the network: `checkin.py` calls `alerts.fetch_movers` with its own client and passes
  the movers in. If the perps part fails (bad settings, missing database), the report renders "Perps
  unavailable: <reason>" and the rest still sends. With `perps: false` (or `enabled: false`) it renders
  "Perps disabled" and no chart.
- Chart: section 6.17, from `store.bars(chart_tf)` (the engine saves every closed bar), with `hours =
  report.chart_hours`, the `base` book's trades and positions, and the bars since `now - 3600 x
  chart_hours - 250 x TF_SECONDS[chart_tf]`.
- A watchlist coin is a **mover** when `|chg_1h| >= report.mover_h1_pct` or `|chg_24h| >=
  report.mover_h24_pct` (percent); the Memes part lists movers first, marked, then the rest of the
  watchlist.
- Message layout, in order, with space and short lines (tables in `<pre>`, at most 32 characters wide so a
  phone does not wrap them):
  1. **Header**: `CTMC Desk · Paper` and the Pacific time.
  2. **📈 Perps**: books table, R first (positions, expectancy in R with its 95% interval, then net
     dollars); "too early to tell" while section 7's thresholds are unmet, and no "best book" line until
     then; the `base` book's equity, today and 7-day P&L, fees and funding, open risk, and its
     `RiskGate.status` line when entries are paused; open positions (side, leverage, entry, mark, uPnL,
     stop and its kind, liquidation price); positions closed in the last hour with their exit reason and
     R; exits by reason (stop-outs vs liquidations); the strongest skipped setup of the hour and why; the
     shadow run's best and worst filter so far (n and mean R) only for filters with at least 100 removed
     setups including 30 losses (6.13), else "too early to rank filters".
  3. **🌐 Market**: per symbol price, 1h and 24h change, trend arrows `1w 1d 4h 1h 15m` (unknown `·`),
     funding per 8h, OI change 1h, buyer share, regime; liquidations or "n/a (price-shock guard only)";
     the next high-impact event (with its source); the top headline; Polymarket lines.
  4. **🐸 Memes**: watchlist movers (DexScreener 1h/24h for `report.meme_watchlist`), candidates and top
     skip reasons, paper meme cash and open positions (the old check-in lines, compacted).
  5. **🩺 Health** (last): perps engine and meme runner heartbeats, bar venue, readiness, clock skew, feed
     status per source, VM load, memory, disk and uptime, process CPU and RSS, version (`CTMC_VERSION`),
     restarts in 24h, the last parity agreement, and "No real orders".
- Every dynamic string is HTML-escaped. Unknown values print `n/a`. Prices use thousands separators (BTC 0
  decimals, ETH and SOL 2). Fractions from health print as percents.
- `deliver`: the same owner-only checks as before. Send the chart with `sendPhoto` (multipart, caption,
  `parse_mode=HTML`), then each part with `sendMessage` (`parse_mode=HTML`, `disable_web_page_preview`),
  1.1 s apart, honouring one `retry_after` (at most 30 s) per message. If the chart fails, still send the
  text ("chart unavailable"). The report counts as sent only when every part is confirmed `ok` from the
  owner's chat id; a part that still fails is logged, not raised.
- `checkin.py` keeps its CLI (`--send`, `--startup`), the names `message()` and `deliver()` used by
  existing tests, and duplicate suppression, now keyed on `(healthy, perps_healthy, complete)`. On open it
  runs `PRAGMA table_info(sent)` and, if `perps_healthy` is missing, `ALTER TABLE sent ADD COLUMN
  perps_healthy INTEGER` (old rows read NULL, so the first new report is never suppressed); a test starts
  from the 3-column file the VM already has. It adds `--preview DIR` to write `desk.png`, `desk.html` and
  `desk.txt` locally.

### 6.21 engine.py and cli.py

```python
class PerpsEngine:                                      # implements feeds.hub.FeedSink
    def __init__(self, pcfg: dict, store: PerpsStore, hub: FeedHub | None = None,
                 news: NewsMonitor | None = None, poly: PolymarketWatch | None = None, *,
                 clock=time.time, sleep=asyncio.sleep, notify: Callable[[str], bool] | None = None,
                 movers: Callable[[], list[dict]] | None = None, env=os.environ)
    async def start(self, now: float) -> None           # restore, choose venue, seed, replay the downtime
    async def step(self, now: float) -> None            # flush, decisions, funding, heartbeat, equity
    async def run(self) -> None                         # start, then the hub and the periodic tasks
    def on_trade(self, symbol: str, trade: Trade, recv_ts: float) -> None
    def on_ctx(self, ctx: MarketCtx) -> None
    def on_book(self, book: BookSnapshot) -> None
    def on_liquidation(self, liq: Liquidation) -> None
    def on_bars(self, symbol: str, tf: str, bars: list[Bar], replayed: bool) -> None
    def on_empty(self, symbol: str, start: int, end: int) -> None
    def on_gap_lost(self, symbol: str, start: int, end: int) -> None
    def on_venue(self, venue: str, reason: str) -> None
    def health(self, now: float) -> dict
```

`pcfg` is the validated perps section. `notify` sends one Telegram text (normally `alerts.deliver_text`
run in a worker thread); `movers` fetches the watchlist (normally `alerts.fetch_movers`). Tests inject
both.

- **Start** (rule 3): refuse unless paper mode; with `enabled: false`, write `perps_health` `{"ts",
  "paper": true, "disabled": true}`, log once and sleep until stopped (exiting would make the container
  restart in a loop); open the store (a foreign or other-version file raises `StoreError` and the engine
  stops with that message, 6.12); restore every book's broker; record the start (`kv perps_starts`,
  last 50); choose the venue; pick the seam U = 00:00 UTC yesterday, or 00:00 UTC of the day that holds
  `perps_last_bar[symbol]` when that is earlier and open positions exist; seed every timeframe up to U
  from `store.bars(src=venue)` topped up from REST (6.14), feeding the seeded 5m bars to the volume
  baseline; then **replay** the 1m bars from U to now, the symbols merged by time, through the steps of
  the backtest (6.18 steps 1-4) for every book and the shadow run: the BarStore and the baseline take
  every bar; funding settlements, `expire_pending`, `fill_pending` (closes queued during the replay fill
  at the next replayed open), `rearm` and the exits run only for bars with `t > perps_last_bar[symbol]`
  (worst case, `now = bar.t + 60`); the event state for bar `t` is `EventCalendar.state(t + 60,
  news.upcoming(t + 60))`; funding comes from the venue's funding history (else the last known rate,
  `meta.funding_estimated`). No entry decisions on replayed bars. `checked_t` and `funding_ts` make a
  bar or a settlement that was already processed before the restart a no-op (6.10). If the gap cannot be
  replayed (U is older than the bar venue's `rest_reach_s`), the seam falls back to yesterday and each
  open position closes as `risk_off` at the worse of its stop fill and the first available price, with
  `meta.gap_unreplayable`. Journal "replayed N min after restart". Only then start the hub.
- **Bars are saved**: every seeded and every closed 1m, 5m, 15m, 30m, 1h, 4h and 1d bar is saved
  (`store.save_bars`, `src` = the venue), so a restart and `parity` can seed from the store; 1d bars are
  never pruned (6.12).
- **Trades**: every trade goes to the BarStore and, for every book, to pending fills and `on_tick` with the
  running low and high since the previous check (checks are never throttled; only saving, health and
  alerts are). Marks go to `on_mark`. Every closed 1m bar (from flush or a backfill) goes through
  `exit_inputs` and every book's `on_bar_1m` (then the shadow's); after every book has processed it,
  `perps_last_bar[symbol]` moves in its own transaction (6.12). Every closed 5m bar adds its
  `rolling_volume` sample to the baseline; every closed 15m bar calls `rearm` on every book.
- **Late bars, empty minutes, lost gaps** (6.14): `on_bars` with 1m bars at or before the last processed
  minute saves them and passes each to every book's `on_late_bar` and the shadow's; `on_empty` calls
  `BarStore.clear_gap`; `on_gap_lost` closes the affected positions with `risk_off`
  (`meta.gap_unreplayable`).
- **Venue switch** (`on_venue`): the contract of 6.14 (new BarStore, baseline and InputState, seeded from
  `store.bars(src=new)` plus REST to a new seam; `venue_switch` stale until ready).
- **Decisions**: once per decision boundary, at `tf_end + grace_s` after every symbol was flushed, for the
  symbols whose decision bar is fresh (`now - tf_end <= decision_max_delay_s`); for a symbol whose bar
  is too old, every book journals `note_skip(symbol, now, "replayed", "decision bar too old: no
  entries")`. Then snapshots -> `evaluate` -> `decide_all` and the shadow run. `step()` calls every
  book's `expire_pending(now)` every second. Trade alerts for `alerts.trade_books` are queued as
  positions open and close.
- **Funding**: section 6.14. `costs.funding: false` turns funding off.
- **Alerts** (when `alerts.enabled` and the Telegram owner settings exist): every `alerts.poll_s`,
  `movers()` and `alerts.mover_alerts`; delivery runs in a worker thread so it never blocks the loop; a
  failed send is logged and dropped. The engine never calls `getUpdates` (the meme runner owns the Telegram
  long-poll).
- Tasks: hub, flush (1 s), decisions, funding, heartbeat and health (10 s), equity (5 min), ctx sample (1
  min), prune (daily, in batches), news, Polymarket, alerts. Shutdown on SIGINT/SIGTERM drops pending
  orders (journaled), leaves positions open and saved.
- **Health** (`kv perps_health`, every 10 s), consumed by the desk report. Units: `chg_1h`, `chg_24h` and
  `oi_chg_1h` are fractions (0.031 = +3.1%); `funding_8h` is a fraction per 8 h; `buy_ratio_1h` is 0..1;
  `volume_z` is in σ; liquidations in USD; trends are +1 / 0 / -1 or null (unknown).

```json
{"ts": 0, "version": "abc1234", "started_at": 0, "paper": true, "disabled": false, "venue": "hyperliquid",
 "books": {"base": {"equity": 0, "open": 0, "open_risk": 0, "day_net": 0, "paused": "", "trades": 0}},
 "market": {"BTC": {"price": 0, "chg_1h": 0, "chg_24h": 0,
                    "trends": {"1w": 1, "1d": 1, "4h": 0, "1h": -1, "15m": null},
                    "funding_8h": 0, "oi_chg_1h": 0, "buy_ratio_1h": 0, "volume_z": 0, "regime": "trend",
                    "liq_1h": {"long_usd": 0, "short_usd": 0}, "readiness": [], "skew_s": 0}},
 "intel": {"next_event": {"title": "", "ts": 0, "kind": "CPI", "source": "forexfactory"},
           "headline": {"title": "", "first_seen": 0, "assets": ["BTC"]},
           "polymarket": [{"question": "", "price": 0, "d24h": 0}]},
 "feeds": [{"source": "hyperliquid", "kind": "trades", "ok": true, "age_s": 2, "detail": ""}],
 "errors_1h": 0, "loop_lag_ms": 0, "decisions_1h": 0, "cpu_pct_1h": 0, "rss_mb": 0,
 "best_skip_1h": {"symbol": "SOL", "side": "long", "score": 68, "reason": "funding crowded"},
 "parity": {"ts": 0, "agreement": 0.0}}
```

  Any value may be null (unknown). `liq_1h` is null when liquidations are unavailable. `paused` is the
  book's `RiskGate.status` line (6.8). `parity` comes from `data/perps-parity.json` (6.18). Health also
  lists unfilled gaps of the last 24 hours, lost gaps, and the BarStore's late counters.
- **CLI**: `python -m ctmc perps run`, `perps status [--probe]`, `perps report [--days N]`, `perps download
  --symbols BTC,ETH,SOL --start YYYY-MM-DD --end YYYY-MM-DD --dest DIR` (fetches `history.backtest_files`),
  `perps backtest --data DIR --start ... --end ... [--books a,b] [--out DIR] [--check] [--force]`, `perps
  parity [--days N]`, `perps compare --mine FILE [--days N]`. One runner per database
  (`data/perps-runner.sqlite` lock, like the meme runner). `--probe` asks every configured venue once and
  prints which answer from this machine.
- **Entry point**: at the very top of `ctmc/__main__.py`, before its heavy imports: `if sys.argv[1:2] ==
  ["perps"]: from ctmc.perps.cli import main; sys.exit(main(sys.argv[2:]))`. The perps process never
  imports the meme stack. `_load_dotenv` moves to `ctmc/env.py` and is re-exported from
  `ctmc/__main__.py`.
- `perps compare` puts the owner's own exported trades next to the books, locally: a CSV whose columns are
  matched case-insensitively with common aliases (open/close time, symbol, side, entry, exit, size or
  notional, leverage, realized PnL, fees). It prints, to the terminal only, trades, win rate, average win
  and loss, profit factor, average hold, losses split into stop-outs and liquidations, and P&L by Pacific
  hour for the owner and for each book. The file is never copied into the database or the repository; a
  path inside the repository is refused unless it is under `data/private/` (git-ignored).

---

## 7. Evaluation protocol (decided before any result is seen)

- **Primary metric**: expectancy per position in R, after fees, slippage and funding. Dollars are shown
  beside R, never instead of it: leverage and sizing change dollars, not the quality of the setups.
- **Sample thresholds**: a book is judged only with >= 100 positions and >= 30 losses. Below that the desk
  and every report say "too early to tell" and rank nothing. A filter is ranked only with >= 100 removed
  setups including >= 30 losses.
- **Uncertainty**: 95% intervals from a block bootstrap by UTC day (2,000 resamples, seed 7). With k books
  compared against base, use the `1 - 0.05 / k` level.
- **How each book is compared** (`stats.compare`): an exit book (`stop5m, retest, no_be, quick, ride,
  scale, flat_events`) on the trigger ids it shares with base (same entries, different management); a
  filter or sizing book (`loose, score70, score80, confirm, night, fixed10, conviction`) on the trades
  base took that it refused versus the trades only it took.
- **Hypotheses stated now**: base holds a proven position (active trail or real breakeven) up to 12 hours,
  the owner's "let winners ride"; `quick` (4 h) and `ride` (48 h) test it from both sides. Event-exit
  results (`flat_events`, the protect policy) count only once `us_events.csv` exists; before that the
  backtests run with fixed entry windows and no event exits, and say so.
- **Viability and robustness**: a book is called viable only when its gross edge is at least twice its
  costs (`viable`), and its result is reported at 1.5x and 2x the modelled slippage. A result carried
  by one symbol (`concentrated`: over 60% of the positive net) is flagged. A robustness run on three
  symbols chosen ex ante (the three largest 2022 USD-M perps by quote volume, BTC, ETH and SOL excluded)
  follows once per-symbol settings (tick, liquidation floor, maintenance margin, leverage ceiling) exist
  for them; until then it is listed as not done.
- **Hold-out**: the latest 6 months of history are kept out of every tuning run. Settings are fixed, then
  the hold-out is run once; any change after that starts a new forward period.
- **Shadow attribution**: `min_score` and the filters are chosen on the in-sample shadow deciles and
  confirmed out of sample.
- **Live versus backtest**: until 2-3 months of live Hyperliquid data are recorded, Binance backtests are
  evidence about Binance, not about Hyperliquid paper. After that, the parity replay and a Binance backtest
  over the same period report the share of common trigger ids and the P&L gap.
- **Hindsight**: BTC, ETH and SOL were picked knowing they did well; results are reported per symbol.

## 8. Tests

- `tests/test_perps_<module>.py` per module. pytest only, no network (`httpx.MockTransport`, injected
  WebSocket `connect`, injected clocks and sleeps), `tmp_path` for every file, nothing written under the
  repository's `data/`. Deterministic and fast (the whole perps suite in seconds).
- Fixtures follow rule 7: recorded payloads only in `tests/fixtures/*.json`, trimmed, with placeholders for
  every address and hash; inline samples in `.py` files use placeholders only.
- Each module tests its edge cases: None inputs, too little history, gaps (never filled with invented
  bars), DST days (2025-03-09, 2025-11-02, 2026-03-08, 2026-11-01) for the volume baseline, the daily loss
  day boundary, the night window and `by_hour`; stop versus liquidation ordering, gap opens and overshoot
  fills, partial fills, funding signs and margin, restart replay (a stop crossed during a 2-hour downtime
  fills as `stop_initial` at the gap bar; a time stop fills at its expiry bar; funding is charged), blocked
  sources, venue failover, malformed feed rows, HTML escaping and message length limits, and the
  no-look-ahead invariant.
- A cross-module test checks that live and backtest compute the same timeframes, the same readiness and the
  same decisions for the same bars, including the same 1w `TrendState` from 800 seeded daily bars.
- Revision 2.1 cases: the cost floor widens a tight 15m stop instead of rejecting it (and `plan_trade`
  then passes the cost check at the default costs); the fill-time widening and the retest-low stop; a
  replayed 1m bar and a replayed funding settlement change nothing (`checked_t`, `funding_ts`); a late
  bar takes a stop with the current stop, takes no partial and never raises `high_water`; a retest
  limit with `expires_at <= T` never fills at T in a backtest; fixed windows block entries but never
  move or close a position; `upcoming` returns None (never `[]`) when stale and `[]` when fresh and
  empty; a missing event state fails closed; a foreign or other-version store raises `StoreError`
  without being altered; `volume_z` scores the 15 minutes that end at the decision; the signed
  extension does not penalise a long below the VWAP; `max_hold_trailing_h` applies only to proven
  positions; a close for a vanished position is dropped and a duplicate close ignored.

## 9. Deployment

- `requirements.txt` adds `matplotlib`, `tzdata`, `defusedxml` (done).
- The Dockerfile takes `ARG GIT_SHA` into `ENV CTMC_VERSION`; the workflow passes the commit (done).
- `deploy/docker-compose.yml` adds a `perps` service (`python -m ctmc perps run`, same data volume,
  `restart: unless-stopped`, SIGINT stop, log limits, `mem_limit: 350m` on the 1 GiB VM). It ships with
  the phase 4 commit, never before the CLI exists. The hourly `checkin` service keeps its command and
  now sends the desk report.
- If an earlier out-of-band tester left a `data/perps.sqlite` on the VM, the engine refuses it
  (`StoreError`, 6.12); move it aside before the first start.
- Keep `data/` on the VM's local disk (WAL needs shared memory; never Azure Files).
- Before the first deploy, check from the VM which venues answer (`perps status --probe`); a US region
  normally reaches Hyperliquid only.
