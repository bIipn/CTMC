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

**Revision 2.2** after the Phase 1 build, which is complete and verified. The bugs found in the
frozen code (`config.py`, `feeds/base.py`) are fixed. This revision records the contract decisions
taken while integrating: the trail-proven rule for flipped trades (6.10), the atomic funding
liquidation (6.10, 6.12), `close(meta=)` (6.10), `maker` and `notional` in trade meta (3, 6.10,
6.13), `resample(until=)` (6.1), `target_levels` as of the trigger bar's open (6.4), Donchian last
among tied levels (6.4), `FeedStatus.symbol` (3), `rest_reach_s` in the source protocol (6.14), a
Binance 403 is a rate limit (6.14), and no entries planned inside event windows (6.8, 6.11). Where
this file and the built code disagreed, the code won and the text now says what the code does: the
exact leverage band edges, the settings that validation refuses, the store's tables and refusals,
and the details of the statistics.

**Revision 2.3** after the Phase 3 build of the desk, the alerts and the check-in, and its polish pass.
Sections 6.17, 6.19, 6.20 and the desk and alert paragraphs of 6.21 now say what the built `charts.py`,
`ctmc/alerts.py`, `ctmc/desk.py` and `ctmc/checkin.py` do (the code won): the test hooks
`alerts._sleep`, `desk._sleep` and `desk._PROC`; the "held" mark that the caller sets; `max_per_hour`
capping mover alerts only; close alerts naming a book other than `base`; `build` without a title and the
check-in's "Startup" label; the check-in's `deliver` taking a report or plain text and raising
ValueError; losses counted by cause; one compact line per feed source; how long each open position has
run; one date style (`Fri Dec 18 10:00 PST`) in the messages and on the chart; and the formats of
`perps-parity.json` and kv `perps_starts`. What the Phase 4 engine must write for the desk and the alerts
is listed in 6.21.

**Revision 2.4** after the Phase 2 build of the features, the signals and the book, and of the end-to-end
and live/backtest parity tests that drive them. Where this file and the built code disagreed, the code
won: 6.6 and 6.11 are rewritten to what `features.py` and `book.py` do, and 6.1, 6.2, 6.4, 6.7 and 6.8
say what the built `bars.py`, `indicators.py`, `levels.py` and `signals.py` do. The data layer: history
is read as of a time (`closed(..., until=)`, 6.1), so a bar stored after a decision's time never changes
it; `clear_gap` closes, and returns, a derived period whose last minutes it confirms empty (6.1); the
volume baseline scores a slot against earlier days only (6.2); `readiness(..., now=)` and
`exit_inputs(..., pcfg=)` (6.6); a decision bar whose last minute had no trades finds `trades` stale in
both paths (6.6); `Strategy(..., tz=)` names the weekday and local time in the volume reason, and the
reclaim levels are exactly three (6.7); `stale_after_s.liquidations` is gone, and a config that sets it
is refused (4, 6.6); the desk shows each readiness item up to 32 characters (6.20). The book (6.11):
`Book.close` for `end_of_data`, `risk_off` and `manual`; `cancel_entries`, run every minute of an event
blackout; the risk gate runs again at the fill; a waiting close that fills inside a real event window
pays the event slippage; the plan is sized from the snapshot's price; a safety skip leaves its trigger id
free, every other outcome is kept with the id in kv (6.12) and named by the "already ..." sentence, and a
row stamped more than 300 s ahead is corrupt; `ShadowBook.fill_pending` and `settle_funding` return the
outcomes they finish. The integrator's decisions for the engine and the backtester, which are still to be
built: every decision is made as of its bar's `tf_end` (rule 4); within one trade, `fill_pending` for
every book and the shadow run comes before `on_tick`, then `on_mark`; a decision bar whose last minute
had no trades closes when the hub's backfill confirms that minute empty (`clear_gap` closes it) or when a
later minute begins, and is decided in a batch of its own while it is at most `decision_max_delay_s`
late, otherwise journaled `replayed` (6.21), and the backtest clears a missing minute in that minute's
own turn and decides such a bar at its boundary (6.18); its step 5 expires waiting entries before it
decides; `InputState.liq_since` follows the hub's liquidation streams through a disconnect and a
reconnect (6.6, 6.14, 6.21); `parity()` lists the four differences inherent to the two paths (6.18).
Section 4 now says that `max_per_hour` caps mover alerts only and that a disabled engine writes its
heartbeat and sleeps instead of exiting. Section 8 lists the new test cases.

**Revision 2.5** after the live check of every data feed against the real APIs and the follow-up pass
on the Phase 2 code. Where this file and the code disagreed, the code won, and this pass changed code
where the check found a fault. Settings (4): `blocked_retry_hours` is gone, since a source blocked in
this region stays off until restart (6.14), and a config that still sets it is refused; `news.rss_poll_s`
ships as 300; `polymarket.url` is the keyset list. Feeds (6.14): `FeedHub.blocked()`; Hyperliquid serves
1m to 1d only; a Binance 403 whose body names the region is `Blocked`, any other its WAF limit, and each
Binance stream first asks a REST ping, since a blocked websocket stays silent; Bybit reads a refused
handshake through `ws_error` like OKX, so only a 403 naming the region turns it off and any other is
retried (`websockets>=14`, 9); OKX connects on port 443, and its records can come long after their time.
Intel (6.15, 6.20): `NewsMonitor.calendar_until()`, and `upcoming()` answers None from the end of the
days the last good answer covered (normally Saturday 00:00 New York); the desk caps "Nothing
high-impact" at that end and says when the new week's calendar is not published yet; Polymarket asks for
100 rows and follows a full page with one more. The book (6.11): a queued entry's trigger row reads
`queued` until it fills (`enter`) or ends (the skip code), each with the time of that outcome, and the
`used` sentences say so; a cancel with a safety code (`event`) frees the id; `ShadowBook.fill_pending`
takes `in_event`; `Book.close` refuses a time before the position opened; a fill that raises is
journaled as skip `shutdown` before the error goes on. The broker (3, 6.10): `Position.stops` keeps when
each stop was in force, and a late bar is checked against the stop of its own minute, so a stop that
trailed up later no longer gives a spurious close. History (6.16) and the movers (6.19) say what the
built code does. 6.18 and 6.21 now list requirements for the backtester and the engine, which are still
to be built. Section 8 lists the new test cases, and section 9 the checks before the first deploy.

**Revision 2.6** after Phases 3 and 4: the shared timing hooks, built before the backtester and the engine so
both decide identically. `ctmc/perps/timing.py` (6.11b) owns the order of 6.18 steps 0 to 6 and of the
engine's trade, tick, backfill and replay paths: a `Sequencer` is handed what happened (a trade, a venue 1m
bar, a minute the venue confirmed empty, a funding settlement, a mark, the clock) and calls the BarStore,
the volume baselines, the books and the ShadowBook in the contract order, makes the decisions as of each
boundary and returns what they did. It settles the open timing questions of revision 2.5: a late batch
decides against the book state as of the boundary because every book event at or after the boundary
waits in an ordered queue until the boundary is decided (6.21 requirement 14, 6.18 requirement 2); a batch
reads its inputs (the last trade, the ctx samples, the order book, the liquidation sources) as they stood at
the boundary (6.21 requirement 15, which makes 6.18 requirement 3 unnecessary once the engine drives the
Sequencer); funding rows are placed on the hour (6.21 requirement 8); late bars go to every book's and the
shadow's `on_late_bar` (6.21 requirement 13); and the backtester's order, `in_event` and collection rules
(6.18 requirement 1) are the Sequencer's. Two orders are now fixed where the spec read either way: a
minute's funding settlements, for every symbol, come first in its turn, before any fill; and the minute
turn of a boundary minute (its expiries and blackout cancels) comes after that boundary's decisions, live
as in the backtest. The parity and end-to-end tests drive both paths through the Sequencer, and the live
parity path now delivers a boundary minute's first trade before the decision run, so a fill really waits
for a late batch.
Then, on top of the Sequencer: `backtest.py` (6.18, with `losers_by_exit`, how each book's losers ended:
stop hit, liquidated or another exit), `engine.py` (6.21), each followed by an adversarial review whose
fixes 6.18 and 6.21 record (a position open across a real data gap closes `risk_off` in the backtest as
live; parity pairs rows only within the retest window; late, foreign or invalid trades never reach the
books; a failed venue switch, a rate-limited restart or a dead feed task no longer stops the engine); a
speed-up that shares each fixed-window value once per bar with bit-identical results (6.6); and `cli.py`,
`ctmc/env.py`, the `perps` dispatch, `deploy/docker-compose.perps.example.yml` (a perps service capped at
350 MB) and `docs/PERPS.md` (6.21, 9). Engine requirements 9, 10 and 16 remain checks to run on the VM
before the first start. At the owner's request ("everything done good or bad must essentially be descriptively
said why and how it came to the conclusion ... so it's a continuous learn"), the explained journal was added
(6.22, `explain.py` and `journal.py`): every paper entry, exit, skip and waiting order is written in plain
English with its signals, size math and a deterministic "what this teaches" line, to
`data/perps-journal/YYYY-MM-DD.md` and a JSONL twin, under each trade alert (`alerts.explain`), into a
backtest's `journal.md` and through `perps journal`; it only reads, so no decision, fill or exit changes.

BTC, ETH and SOL perpetual futures, long and short, scanned around the clock and traded **on
paper only**. Several books trade the same signals in separate simulated accounts. Each book
differs from `base` in **one** setting, so a difference in results has one cause. A shadow run
follows every setup, taken or not, so the value of every filter can be measured. A backtester
replays history through the same code. An hourly Telegram desk report and instant alerts show
the results.

This file is the contract between the modules. Shapes live in `ctmc/perps/models.py`, settings
and their defaults in `ctmc/perps/config.py`, and the feed source protocol in
`ctmc/perps/feeds/base.py`. If this file and that code disagree, the code wins and this file gets
fixed. The three files are frozen during a build phase: a builder who needs a change reports it
instead of making it.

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
   decision: the first trade live, the next 1m open in a backtest. A decision is made as of its
   bar's `tf_end`; one made more than `decision_max_delay_s` late never opens a position (6.21 says
   when a decision is late), and bars replayed after a restart only manage exits.
5. **One bar venue.** Every bar of a run comes from one venue: seeded, backfilled and built from
   live trades. OI, funding, mark and book come from that venue too. Two venues are never spliced
   into one series (6.14).
6. **Network only where named:** `ctmc/perps/feeds/*`, `ctmc/perps/news.py`,
   `ctmc/perps/polymarket.py`, `ctmc/perps/history.py` (downloads), `ctmc/alerts.py` (DexScreener
   and Telegram) and `ctmc/desk.py` (Telegram). Every other module is pure, plus SQLite in
   `store.py` and local files where named (the backtest report, `perps-parity.json`, and the explained
   journal that `journal.py` appends, 6.22).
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
  timing.py        Sequencer: the order and timing of the steps the engine and the backtester share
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
  explain.py       plain-English explanations of entries, exits, skips and waiting orders (pure, 6.22)
  journal.py       the explained journal: Journal (collector), day files, backtest stream, reader (6.22)
  flow.py          the rules of the "follow the buyers" account: ranking, orders, coin names (pure, 6.23)
  flow_book.py     FlowBook: that account, cross margin, in the shared store (6.23)
  flow_data.py     DayArchive: every coin's finished days from Binance's public files (6.23)
  flow_desk.py     FlowDesk: the loop that ranks, trades, pays funding and guards the account (6.23)
  cli.py           `python -m ctmc perps run|status|report|download|backtest|parity|compare|journal`
  data/us_events.csv   static US release calendar (optional; built from official schedules)
ctmc/alerts.py     DexScreener movers, mover and trade alerts, deliver_text (no matplotlib, no meme imports)
ctmc/env.py        _load_dotenv (moved from ctmc/__main__.py, which re-exports it)
ctmc/desk.py       the hourly Telegram desk report (perps + market + memes + health)
ctmc/checkin.py    CLI that builds and sends the desk report (keeps its name for compose)
```

**Revision 2.7** (December 2026) adds settings for faster paper trading. Each default keeps the behaviour above;
`config.yaml` turns them on. `strategy.leaders`, `leader_weight` and `leader_push_atr`: a follower's bias is
`(1 - w) * own + w * leader`, and the filter blocker `leader` (after `bias`) fires when the leader's last five
closed minutes moved at least `leader_push_atr` x its ATR(15m) against the trade; a leader whose bars are
missing, late or short is ignored. `reclaim_wick`: a bar that made the sweep's extreme, with a wick of that share
of its range on 1.5x the mean volume of its 20 bars before, confirms a reclaim. `reclaim_swing_tf`: `5m` adds the
latest confirmed 5m swing (level kinds `swing_5m_low`, `swing_5m_high`). `pullback_trend_tf`, `flip_tf` and
`wick_tf` name the timeframe of the pullback's trend, of the exit's trend flip (still `ExitInputs.trend_1h`) and
of the context wick. A `trend_weights` entry of 0 leaves that timeframe
out, of readiness too, so a coin too young for a 1w trend can trade. A rate-limited REST call at start is tried
up to 6 times. `risk.refill_below_usd` and
`refill_usd` add paper money after a close; the amount is worked out from the closed trades, is part of equity
and free margin, and is never part of realized results.

**Revision 2.8** (December 2026) adds re-entry and eight coins. `risk.reentry_max` (0 = off) and
`reentry_window_min`: when a book's last finished trade on a coin and side was a loss that ended at its stop, and
the decision bar closes back past that trade's entry within the window, the book gets its own setup of kind
`reentry` (`Strategy.reentry`, `Book.reentry`). It is scored, blocked and planned like any setup, so the trend must
still agree; its stop sits 0.2 ATR(15m) behind the extreme since the stop-out, then the floor. It is exempt from the
`kinds` list and from the cooldown, not from the losing-streak pause or any other limit. At most `reentry_max`
re-entries run in a row. The state is read from the closed trades, so a restart changes nothing, and the shadow
run does not follow re-entries. `SYMBOLS` gains HYPE, ZEC, XRP, NEAR, PUMP (PUMPFUNUSDT on Bybit), ENA, ONDO and WLD.

**Revision 2.9** (December 2026) adds the long-hold book, `swing`: the sixteenth registered book and the first that
is a strategy of its own, not base with one change. A new setup kind `swing` (`Strategy._swing`, 6.7): the 4h bar
that closed within the last 300 s (so a decision delayed by a stale feed can still take it) closed beyond the
extreme of the `strategy.swing_lookback` (30) closed 4h bars before it. Its level kind is `donchian_4h`, its
trigger id is the same on every decision bar of those 300 s, the setup part of its score is a flat 0.4, and the
score only ranks coins that signal together. Its one stop is the new basis `4h` (`STOP_BASES` 15m, 5m, 4h):
`strategy.swing_stop_atr` (3.0) x ATR(4h) from the decision price; the 15m noise floor does not apply to it, the
fixed and the cost floor do (6.8). The other kinds have no 4h stop and `swing` has no 15m or 5m stop, so every
other book refuses a swing setup (a filter code, or `kind`) and the swing book takes nothing else; validation
refuses `stop_basis: 4h` without `kinds: [swing]`, and the reverse. `min_rr` joins `PASS_KEYS` (the swing book
sets 0: no room rule). Exits (6.9): `trail_tf` may be `4h` (the exit inputs carry ATR(4h), 6.6),
`flip_tighten_atr: null` switches the trend-flip rule off, and both max holds null mean no time limit. The book
pins every setting its rules rest on (4), so retuning base in config.yaml never changes it; config.yaml may still
retune it under `variants.swing`. It is judged on its own record, as neither an exit book nor a filter book (7).
The explained journal has its wording (6.22). The alerts and the desk print a hold of three days or more as
`45d 7h` (6.19, 6.20), and the hourly text has one block for each book in `alerts.trade_books` besides base: its
equity, its open trades with how long each has been open, and its realized result (6.20). The rules were chosen in
`research/long_hold.py`, a study on hourly history that is not a backtest of this code (`setups/README.md`).

**Revision 2.10** (December 2026) adds a second long-hold book, `swing1h`: the seventeenth registered book, the
`swing` rule read on 1h bars with its own $1,000. `models.SWING_TFS` names the long-hold kinds and the bars each
reads (`swing` 4h, `swing1h` 1h); a kind's settings are `strategy.<kind>_lookback` and `strategy.<kind>_stop_atr`.
The new setup kind `swing1h`: the 1h bar that closed within the last 300 s closed beyond the extreme of the
`strategy.swing1h_lookback` (120, the same five days as 30 4h bars) closed 1h bars before it; level kind
`donchian_1h`. Its one stop is the new basis `1h` (`STOP_BASES` 15m, 5m, 4h, 1h): `strategy.swing1h_stop_atr`
(3.0) x ATR(1h) from the decision price. The book's pinned settings are the swing book's with `kinds: [swing1h]`,
`stop_basis: 1h` and `trail_tf: 1h` (`config._long_hold_book` builds both). The one shared strategy returns both
kinds on the same decision; each long-hold book takes its own and refuses the other's (`kind`), and validation
ties each kind to its own basis, so no book can trade both. The explained journal words it as a "1h breakout"
(6.22) and the hourly text titles its block "Long holds 1h" (6.20). Its study: `research/long_hold.py --book
swing1h` (`setups/README.md`).

**Revision 2.11** (December 2026) fixes what a backtest reads for a ticker the site has used for two coins
(6.16, `history.REUSED_TICKER_SINCE`): PUMPUSDT's files are read from 10 July 2025, the first day of pump.fun's
PUMP. Before, a backtest that reached into 2025 seeded PUMP's daily and 4h history with another token's bars.
Nothing changes for the live engine, which never reads these files, or for backtests that start in 2026.

**Revision 2.12** (December 2026) lets the desk say which settings run and what they have made. No default changes
how it trades.
- `setup` (`""`) names the settings of config.yaml, as `setups/README.md` does. The engine keeps kv `perps_setups`
  (6.21) and its heartbeat carries `setup` and `setup_since`: when these settings first ran, across restarts and new
  code under the same name; settings without a name start over with each version.
- `open_books` (`null` = every book) lists the books that may open trades. A book left out decides nothing
  (`Book.opens` is False: `decide_all` passes it over, without a journal row, a re-entry or a replayed skip) and
  finishes the trades it holds as before: stops, trails, time limits and funding go on. `[]` pauses every book. A
  backtest follows it too, except for books it is asked for by name.
- `stats.by_day` and `equity_at` (6.13) and `paper.paper_refills` give a book day by day: positions closed, won and
  their net, the account at the end of the day, and what it moved, open trades counted and added paper money left
  out. `perps report` prints it for base and the books of `alerts.trade_books`, with the days up and each refill of
  the window; `perps status` prints the setup's line and marks a book that opens nothing new.
- The hourly text (6.20) opens with the setup: its name, since when and on which version it runs, and what the
  books it reports made together so far, today, and on how many of the full days before. While base is left out of
  `open_books`, the other books come first, base is one line ("Short-term trades · off, no new ones") with the
  trades it still holds, the hour's closes show only when there are some, and the caption and the picture show the
  books that do trade.
- `models.BOOK_TITLES` calls `swing` "Long holds" and `swing1h` "Long holds 1h" in pings, text and picture alike.
- The picture (6.17) writes open positions on each panel's title row instead of over the candles, its panels are
  taller, and its price scale never crowds.
- The deploy workflow prints the VM's paper results after each deploy: what runs now, the replaced setup from its
  deploy to this one (the perps container's creation time), and the last 30 days.

**Revision 2.13** (December 2026) adds the "follow the buyers" account (6.23), switched off by default
(`flow.enabled`). It is no book of the pipeline: it ranks about a hundred coins once a day by who is the aggressive
side and what funding costs, holds the ten best long and the ten worst short on its own $2,500, and runs as a task
of its own beside the books, in the same store under the variant `flow`. `EXIT_REASONS` gains `rank_left`,
`cut_back` and `delisted`; `HyperliquidSource.markets()` gives every perp's price, day's dollars, leverage and
whether it is delisted; `history.read_dollars` reads the dollars traded and the dollars aggressive buyers spent;
`history.download` takes `may_be_missing`. Alerts, desk, picture, `perps status` and `perps report` show the account
while it is on (6.17, 6.19, 6.20), and nothing about it while it is off. With `flow` off no other book changes.

**Build phases.** Phase 0: `models.py`, `config.py` and `feeds/base.py` match this revision and are frozen.
Phase 1, in parallel: bars, indicators, levels, regime, events, risk, exits, paper, store, stats,
feeds, news, polymarket, history (amend), charts (built). Phases 0 and 1 are done and verified
(revision 2.2). Phase 2: features, signals, book, built against revision 2.2 under the same rule:
`models.py`, `config.py` and `feeds/base.py` stay frozen, and a builder who needs a change there
reports it. Phase 2 is done and verified (revision 2.4), with one change to `config.py`:
`stale_after_s.liquidations` is gone (4). Revision 2.5 changed two frozen files again: `config.py` drops
`blocked_retry_hours` and ships the new `rss_poll_s` and `polymarket.url` defaults (4), and `Position` in
`models.py` gains `stops` (3, 6.10).
Revision 2.6 adds `timing.py` (6.11b), the shared timing hooks, ahead of the backtester and the engine; it
changes no frozen file.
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
- `FeedStatus(source, kind, ok, last_ts=None, detail="", symbol="")`: `symbol` is set on a
  per-symbol row (trades) and is `""` for a row about the whole source.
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
- `Position`: an open position. `qty0`, `high_water` and `low_water` default to `None` and are filled from
  `qty` and `entry` in `__post_init__`, so a row saved by an older version restores correctly.
  `partial_px` and `partial_pct` carry the partial target; `venue` the bar venue at the fill. `funding_ts`
  is the time of the last funding settlement applied and `checked_t` the open time of the last 1m bar
  `check_bar` processed, so a replay after a crash never pays funding twice or re-checks a bar against a
  stop that moved after it. `stops` (revision 2.5) lists when each stop was in force, `[time, stop,
  stop_reason]` rows oldest first with the newest 64 kept, so a late bar is checked against the stop of
  its own minute (6.10); a row saved before it existed loads with `[]`. Property `riding` is True when the
  stop sits at or beyond entry (long: `stop >= entry`). A position is **proven** when `trail_active` or
  `breakeven_done` is set (6.9). `meta` holds what the broker copies from the plan and the setup at the
  fill: `cost_usd`, `cost_r`, `cap`, `basis`, `level`, `target`, `maker` (True for a maker entry) and
  `notional` (the entry notional), plus `event_protect` once the event stop is set (6.9).
- `ClosedTrade`: one closed piece. `piece` is 1, 2, ... for the pieces of a position in order, and
  0 for a combined row that covers the whole position. Property `outcome` is `win`, `loss` or
  `scratch` (`|r_multiple| <= 0.05`; by `net` when R is unknown). `meta` carries, for the **whole**
  position: `r_usd` and `cost_usd`, and when known `cost_r`, `cap`, `basis`, `maker`, `notional`,
  `venue` and `event_protect`. A piece may also carry `late_gap` (filled on a late gap bar, 6.10),
  `funding_exhausted` (funding used up the margin), the caller's keys from `close(meta=)` (such as
  `gap_unreplayable`) and `post_exit_mfe_r` (added later with `update_trade_meta`, 6.11). A
  combined row adds `pieces`, the number of pieces.
- `StoreError(Exception)`: a database file this code may not use (another schema version, tables it
  did not create). It lives in `models.py` because the broker's `restore()` and the intel store in
  `news.py` raise it too; `store.py` re-exports it (6.12). The file is never altered.
- `Decision`: one journal line per book per setup: `action` enter or skip, `code` (a `SKIP_CODES`
  value for a skip, `""` for an enter), `reason`, `plan`, `components`, `blockers`, `features`.
- `Action`: `move_stop`, `close` or `flag` (`flag` records a state change: `stop_breakeven`,
  `trend_flip` or `event_protect`).
- `ExitInputs`: what the exit manager reads from closed bars (6.6).
- `ShadowOutcome`: the result of one shadow trade with every book's verdict on its setup.
- Code lists: `SIDES` (long, short), `SYMBOLS` (BTC, ETH, SOL), `TIMEFRAMES`, `TF_SECONDS` (fixed
  lengths only: no `1M`; use `bars.tf_end` for month ends), `SETUP_KINDS` (breakout, pullback,
  reclaim, donchian, reentry, swing, swing1h), `SWING_TFS` (the long-hold kinds and their bars: swing 4h,
  swing1h 1h), `SAFETY_BLOCKERS`, `FILTER_BLOCKERS`, `SKIP_CODES`, `STOP_BASES` (15m, 5m, 4h, 1h),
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
removed; a book set to `null` keeps its registered overrides, and so does a book's section set to
`null`. A book may override any `risk` or `exits` key, but only the **pass-level** strategy keys
in `PASS_KEYS` (`min_score, kinds, require_confirm, min_volume_z, hours_pt, ignore_blockers,
entry_mode, retest_minutes, stop_basis, min_rr`), because the signal is computed once for all books.
Validation rejects any other strategy key in a book with a message such as
"perps variants.x.strategy.bias_min changes the shared signal: set it in the base strategy".

Validation also rejects:
- any setting name that `PERPS_DEFAULTS` does not have at the same path ("perps setting strategy.min_scor
  is unknown"; inside a book the message gives the full path, "perps setting
  variants.no_be.exits.breakeven_at is unknown"; `stale_after_s` has no `liquidations` key, so a config
  that still sets one is refused this way, 6.6; so is `blocked_retry_hours`, gone since revision 2.5
  because a source blocked in this region stays off until restart, 6.14), except inside maps keyed by data
  (`config.FREE_MAPS`: `strategy.trend_weights`, `strategy.trend_ema`, `strategy.allowed_regimes`,
  `strategy.liq_climax_floor_usd`, `strategy.tick`, `strategy.weights`, `events.windows_min`,
  `max_leverage`, `maintenance_margin`, `report.meme_watchlist` and `polymarket.groups`, keyed by
  timeframe, symbol, setup kind, score component, event kind, watchlist coin or Polymarket group), whose
  keys must be text and are checked where a fixed list exists: the symbol keys of `max_leverage`,
  `maintenance_margin`, `strategy.tick` and `strategy.liq_climax_floor_usd` must be in `SYMBOLS`,
  `strategy.weights` must hold exactly the six score components, and `strategy.allowed_regimes` and
  `events.windows_min` must list every kind;
- a book name that is not in `PERPS_DEFAULTS["variants"]`: the book list is registered in advance
  (section 7), so a typo cannot add one more book cloned from base;
- a book that is not a mapping, `null` or `false`, and a book section that is not a mapping or `null`;
- counts and minutes that are not whole numbers written as integers (`max_open_positions`,
  `max_same_direction`, `losing_streak_pause`, `retest_minutes`, `breakout_lookback`, `ema_fast`,
  `ema_slow` and the `trend_ema` pairs, `cooldown_after_loss_min`, `event_exit_min`, `max_per_hour`,
  `max_items`, `keep_per_group`, the volume-baseline sample counts, `warmup_days`, `retention_days`):
  `2.5` is a typo, and `2.0` is refused too, as is `true`;
- a number that is not finite, including an integer too large for a float (the error is a
  `ValueError` naming the setting); this covers each `trend_ema` period too, and a pair must also be
  a two-item list with `2 <= fast < slow`;
- list settings (`kinds`, `allowed_regimes`, `ignore_blockers`, `sources`) that hold anything but
  distinct names from their fixed list (a nested list or mapping is refused with the same `ValueError`,
  never a crash), and an `alerts.trade_books` or `open_books` entry that is not a book name (for `open_books`,
  also a book the configuration removed);
- a `setup` that is not one line of at most 40 printable characters without spaces around it;
- a `risk.risk_by_score` that is not a list of `[min score, loss cap]` rows ascending by score;
- `regime.chop_er >= regime.trend_er` (one efficiency ratio would read as chop and as trend) and
  `regime.range_adx > regime.trend_adx`;
- `strategy.breakout_lookback_h` above 24: with 1m decision bars, a longer Donchian needs more
  closed bars than the 1m store keeps (1500, 6.1; 6.4 reads exactly the window, closed by the trigger
  bar's open);
- an `events.fixed_windows_et` that is not a non-empty list of `["HH:MM", "HH:MM"]` pairs, times
  00:00-23:59 (an end may be `24:00`), each starting before it ends: an empty list would switch off
  the fail-closed fallback of 6.5;
- poll intervals under 30 s (news RSS, Polymarket, alerts), a calendar poll under 300 s, and feed
  URLs that are not `https://` (more than 20 RSS feeds too);
- a `decision_tf` that is not one of `1m`, `5m` and `15m` (the timeframe whose closing bar is decided);
- `grace_s >= decision_max_delay_s` (every decision would arrive too late);
- a book with 5m stops whose `min_stop_pct` is below `config.cost_floor(costs, max_cost_share)`
  (every setup would fail the cost check), and any book whose cost floor exceeds 5%.

**Intel polling defaults** (revision 2.5): `news.rss_poll_s` is 300 (headlines every 5 minutes; the
unknown-age gap of 6.15, `max(30 min, 2 x rss_poll_s)`, stays 30 minutes), `news.calendar_poll_s`
21600, `polymarket.url` `https://gamma-api.polymarket.com/markets/keyset` (the keyset list, 6.15) and
`polymarket.poll_s` 300.

`perps: false` in config.yaml means `{"enabled": false}`; `perps: true` or an empty section means the
defaults; any other non-mapping is an error. With `enabled: false`, `perps run` does not exit: the
engine writes the disabled heartbeat, logs "perps disabled in config.yaml" once and sleeps until
stopped (6.21), and the desk prints "Perps disabled".

Portfolio limits are the same numbers in every book but `swing` and `swing1h` (`cluster_risk_usd` 30: two full-risk trades in
one direction; `daily_loss_usd` 45), so a book that changes its loss cap changes only that.

`base` is the owner's method made explicit (6.7): 15m-structure stops with a noise floor that also
covers costs (a stop too tight for the fees is widened, never skipped for them); trend, regime,
15m-structure and daily gates; level breakouts, pullbacks and sweep-and-reclaim entries; kind-aware
confirmation, scored; score >= 60; $100 margin with the leverage fitted from 20x / 10x / 5x to a $15
planned-loss cap; breakeven after +1.5R once a 15m higher low has formed; a 3 x ATR(15m) chandelier
trail; positions still at risk close after 4 hours, proven positions (an active trail or a real
breakeven) may run 12 hours; stops pulled to breakeven before high-impact releases from a real
calendar.

**Leverage bands at the default costs.** `config.cost_frac` is 0.17% of notional, so the cost floor
for 15m stops is a 0.54% stop (from the decision price). With $100 margin, the planned loss is about
`100 x L x (stop % + 0.15%)`, the stop measured from the fill: 20x fits stops from the floor to 0.60%,
10x 0.60-1.35%, 5x 1.35-2.85%; a wider stop is skipped (`loss_cap`). 6.8 gives the exact edges.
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
| `no_be` | the stop never moves to breakeven, event protect included |
| `quick` | proven positions also close after 4 hours (what the earlier evidence favoured) |
| `ride` | proven positions may run 48 hours |
| `fixed10` | always 10x; the setup is skipped when the planned loss is over the cap |
| `conviction` | the loss cap follows the score: 60+ $10, 72+ $15, 84+ $25 |
| `scale` | takes 50% off at the target level with a maker limit (at 2R, `partial_fallback_r`, when there is no target); breakeven only after that fills |
| `flat_events` | flattens before high-impact releases from a real calendar instead of protecting |
| `night` | enters only 00:00-04:00 Pacific (the owner's old hours) |

`swing` (revision 2.9) is not in that table: it is a strategy of its own, built to hold for days to months, and
every setting below is pinned in its registered overrides.

| `swing` | |
|---|---|
| strategy | `kinds: [swing]`, `stop_basis: 4h`, `min_score` 0, `min_rr` 0, every filter blocker ignored (bias, leader, structure, daily, regime, extension, chase, funding; the safety blockers still apply), no confirmation, volume or hours rule, market entries |
| risk | $100 margin at the highest rung of 10, 8, 6, 5, 4, 3, 2.5, 2, 1.5, 1.2, 1 whose planned loss fits $20; `min_notional_usd` 100; 8 positions, 8 in one direction; `cluster_risk_usd` 200 and `daily_loss_usd` 400, both above 8 x $20, so the 8 slots are the limit; no cooldown, no re-entry, no losing-streak pause |
| exits | no breakeven; a chandelier trail `10 x ATR(4h)` behind the best price from 0.1R, never closer than 1R; no trend-flip rule, no partial, no time limit; `event_policy: hold` (entries still pause in event windows, a safety blocker) |

`swing1h` (revision 2.10) is that table on 1h bars and nothing else changed: `kinds: [swing1h]`, `stop_basis:
1h`, and the trail `10 x ATR(1h)` behind the best price. Its stop and trail sit about half as far as the 4h
book's, so it trades about three times as often and holds for days where the 4h book holds for weeks.

`flow` is not a book of `variants`: its settings have a section of their own, `perps.flow` (6.23), checked by
`config._check_flow`: `refill_below_usd` under `starting_equity`; `gross` above 0 and at most 5; 1 to 50 places a
side; `top` 30 to 500; `0 < enter <= leave <= 0.5` with `enter` under 0.5, so that no coin stands on both sides or
leaves as it enters; `short_profit` 0 to 0.95; `short_rest_days` 0 to 30; `min_age_days` 30 to 60, the days the
archive keeps; `hour_utc` 12 to 23, after Binance's files are out; `stale_days` 2 to 30.

The **shadow run** is not a book: it follows every setup that has a stop (blocked or not, every
kind, one shadow trade per trigger id) with base exits and no portfolio limits, and records each book's
verdict on it, including the risk plan's refusals such as `cost` and `loss_cap` (6.11). It answers
"does this filter remove more winners or more losers?".

**Instant alerts** (`alerts`): between hourly reports the engine sends a short Telegram message when
a coin on `report.meme_watchlist` moves at least `meme_h1_pct` in an hour or `meme_h24_pct` in a
day, when BTC, ETH or SOL moves at least `perps_h1_pct` in an hour, and when a book listed in
`trade_books` opens or closes a position. Each coin and direction alerts at most once per
`cooldown_h`, and at most `max_per_hour` mover alerts go out in an hour; trade alerts (a book
opening or closing a position) are never capped (6.19). A move is reported whether or not anything
was bought: the owner missed a +10% FARTCOIN hour because only buys were announced. `alerts.explain`
(true by default; true or false only, anything else is refused) puts the journal's short plain-English
explanation under each trade alert (6.22).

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
| volume_z | 5 samples of the same 5-minute slot and day type from earlier days (today's own sample never counts) |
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
def resample(bars: Sequence[Bar], tf: str, until: float | None = None) -> list[Bar]
class BarSeries:                                     # one symbol, one timeframe
    def __init__(self, tf: str, maxlen: int)
    closed: deque[Bar]                               # closed bars, oldest first, strictly increasing t
    current: Bar | None                              # the bar still forming (closed=False)
    rejected: int                                    # bars add() refused: still forming, or not newer
    def add(self, bar: Bar) -> bool                  # append a closed bar; False (and counted) if not newer
    def last(self, n: int) -> list[Bar]
DEFAULT_MAXLEN: dict[str, int]                       # the default maxlen per timeframe (below)
class BarStore:                                      # all symbols, all timeframes, ONE venue
    def __init__(self, symbols, venue: str = "", maxlen: dict[str, int] | None = None)
    venue: str
    late_trades: int; late_bars: int; foreign: int   # counters for health
    invalid: int                                     # malformed trades and bars that were dropped
    def series(self, symbol: str, tf: str) -> BarSeries
    def closed(self, symbol: str, tf: str, n: int | None = None, *, until: float | None = None) -> list[Bar]
    def on_trade(self, symbol: str, trade: Trade, recv_ts: float | None = None) -> dict[str, list[Bar]]
    def on_bar_1m(self, symbol: str, bar: Bar) -> dict[str, list[Bar]]
    def flush(self, symbol: str, now: float, grace_s: float = 2.0) -> dict[str, list[Bar]]
    def seed(self, symbol: str, tf: str, bars: Sequence[Bar], until: int) -> int   # bars accepted
    def gaps(self, symbol: str, since: float) -> list[tuple[int, int]]           # unfilled 1m periods [start, end)
    def clear_gap(self, symbol: str, start: int, end: int) -> dict[str, list[Bar]]   # the venue confirmed no trades
    def skew(self, symbol: str) -> float | None                                  # median(recv_ts - trade.ts), last minute
    def last_price(self, symbol: str) -> float | None
    def last_1m(self, symbol: str) -> int | None                                 # t of the last closed 1m bar
```

The `dict[str, list[Bar]]` results map each timeframe to the bars that closed in that call.

`closed(symbol, tf, n, until=t)` returns the last n of the bars that had closed by `t` (`tf_end(bar.t,
tf) <= t`), oldest first: the close-time cut comes first (a bisect on the bars' open times; `1M` bars
by their end) and the tail after it, so bars stored after `t` (a replay, or a decision computed late)
never shorten the window. An `until` that is not a finite number (a bool or a str included) raises
`ValueError`. Without `until`, `closed` returns the last n closed bars as before. signals and levels read
history only through `closed(..., until=)` (6.4, 6.7); features makes the same cut on the series itself
(the bars closed by `now`, then the last n, 6.6).

- **Derivation**: `1m -> 5m, 10m, 15m, 30m, 1h, 4h, 1d` and `1d -> 1w, 1M`. A derived bar's `o` is its
  first child's open, `h`/`l` the extremes, `c` the last child's close, `v` the sum, `buy_v` the sum
  (None if any child's is None), `n` the sum (None if any is None), `src` the store's venue. A
  derived bar closes when the child that completes its period closes, when a child of a later
  period arrives, or when `clear_gap` confirms that every minute after its newest child was empty
  (below).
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
    forming bar, the forming bar closes first; with `bar.t` at or before the last closed 1m bar, or
    between the last closed minute and the forming one (before the forming bar's open), the bar is
    ignored and counted in `late_bars`.
  - **Invalid input is dropped and counted in `invalid`**: a trade or bar whose time lies outside
    [1970-01-01, 9999-12-01) UTC; a trade with a price or size at or below zero, or stamped more than
    600 s after its receive time (it would make every later trade late); a bar whose `t` is not a
    whole number of seconds (for `on_bar_1m`, not a whole minute), with a price at or below zero, a
    negative volume, or a high or low that does not contain the open and close; and a forming bar
    (`closed=False`) passed to `on_bar_1m` (`seed` skips forming bars without counting them). A
    `buy_v` above `v` or below 0, or a trade count that is not a whole number, becomes `None`
    (unknown), never 0.
  - When a trade or a 1m bar arrives one or more whole minutes after the last closed 1m bar ended, the
    missing minutes are recorded as a **gap**; nothing is filled in. The FeedHub backfills from the same
    venue's REST before it releases newer trades (6.14), so a backfilled bar is always newer than the last
    closed one. A flat zero-volume bar exists only when the venue's REST returned one.
  - `clear_gap(symbol, start, end)`: the venue's REST covered the whole minutes in [start, end) without
    a bar (no trades at all). They are recorded as confirmed empty and stop being a gap (now, or when
    the next bar arrives); no bar is created for them. A range without a whole minute changes nothing.
    When no 1m bar is forming, `clear_gap` then closes every derived period (5m to 1d, then 1w and 1M
    through a day it closed) whose end falls in (start, end], provided every minute after the period's
    newest bar is confirmed empty (for 1w and 1M, every minute after its newest day). It returns the bars
    it closed per timeframe like `on_bar_1m`, or `{}` when none closed. So a decision bar whose last
    minute had no trades closes as soon as the backfill clears that minute, live and in a backtest,
    instead of when a later minute begins. A period with a missing minute that is not confirmed empty,
    or any period while a minute is forming, still closes only when a later minute begins: closing it
    early would hide that minute, whose gap is recorded only then.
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
  rejects them (`ValueError`, as for an `until` that is not a finite time). `seed` returns how many
  bars it accepted; an invalid closed bar is counted in `invalid`, and a derived bar that is not
  newer than the seeded history is dropped and counted in `late_bars`. The symbol's seam is the
  largest `until` seeded; a trade or 1m bar older than it is ignored and counted in `late_trades` /
  `late_bars`, as is a later `on_bar_1m` for a period already closed.
- **`resample(bars, tf, until=None)`** derives closed `tf` bars from children with the live rules:
  forming, malformed and not-newer children are skipped, a partial first period is dropped, and a
  period that is not provably complete at the end is left out (the child length is read from the
  spacing of the children; children longer than `tf` give `[]`). `until` is a time known to have
  begun: a period that ended at or before it is over, so it is closed even when its last child is
  missing. Without it nothing changes. This is the 10m seed: `backfill` serves no 10m bars (6.14), so
  the engine builds them with `resample(seeded_5m, "10m", until=seam)`, and the last 10m period
  before the seam closes even when the venue has not yet published its final 5m bar.
- The seam is the same live and in a backtest: live, 00:00 UTC yesterday (earlier when the downtime
  replay needs it, 6.21); in a backtest, 00:00 UTC one day before the first replayed day. The 1m bars from
  the seam onward go through `on_bar_1m` in order before any decision.
- **One venue**: a bar whose `src` is set and differs from `venue`, or a trade whose `source`
  differs, is rejected and counted in `foreign`.
- Default `maxlen` (`DEFAULT_MAXLEN`): 1m 1500, 5m 2000, 10m 1000, 15m 3000, 30m 1000, 1h 1000,
  4h 600, 1d 800, 1w 300, 1M 120. A `maxlen` dict passed to `BarStore` replaces only the timeframes it
  names. `BarSeries.add` refuses a bar that is still forming or not newer than the last closed one and
  counts it in `rejected`.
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
  slot), a deque of the last `weekday_samples + 1` / `weekend_samples + 1` volumes: the extra place holds
  today's own sample, which is stored before the decision reads the baseline, so it never pushes out an
  earlier day. On the fall-back DST day the repeated hour keeps only its first occurrence (fold 0); a
  slot that does not exist on the spring-forward day is simply missing. `z(end_ts, volume)` compares the
  volume with the samples of its own slot and day type from earlier days only: the newest
  `weekday_samples` (`weekend_samples`) of those that ended at least 12 hours before `end_ts` (never
  itself, nothing later). Robust z = `(v - median) / (1.4826 * MAD)`; when MAD is 0, the mean and the
  sample standard deviation; when that is 0 too, or there are fewer than `min_samples` earlier days,
  None. `min_samples` and `samples(end_ts)` count earlier days only.
  Callers add one sample per closed 5m bar (`rolling_volume` of the last three), live and in a backtest,
  starting with the seeded 5m bars (6.14, 6.18).
- Callers pass bounded tails; each function takes the window it needs from the end. Indicators read
  closed bars only: a bar marked `closed=False` is not history yet and is left out (so are regime and
  levels, 6.3 and 6.4).

### 6.3 regime.py

```python
def classify(bars_15m, bars_1h, rcfg: dict) -> str     # "trend" | "range" | "chop" | "unknown"
def recent_failed_breakout(bars, side: str, lookback: int = 24, n: int = 12, within: int = 2) -> bool | None
def price_shock(bars_1m, atr_15m: float | None, mult: float = 2.0, n: int = 5) -> bool | None
```

`rcfg` is `pcfg["regime"]`.

- `chop`: efficiency ratio of the last 20 15m moves (`efficiency_ratio(closes, 20)`, so it needs 21
  closed 15m bars) < `chop_er` (0.15) and the mean of `upper + lower` wick fractions over the last 12
  15m bars > `chop_wick` (0.55).
- `trend`: ADX(14) on 1h >= `trend_adx` (22) and the 15m efficiency ratio >= `trend_er` (0.30).
- `range`: ADX(14) on 1h < `range_adx` (18), and not chop.
- otherwise, or with too little data: `unknown`. Chop is checked first, then trend, then range.
  Every input must be known (the ER, the wick mean and ADX(14) on 1h); otherwise the regime is
  `unknown`, even when the 15m bars alone look like chop: the context score penalises `unknown` and
  not `chop`, and a regime known less well must never score better.
- `recent_failed_breakout(long)`: within the last `lookback` bars, a bar i closed above the high of
  the `n` bars before it and one of the next `within` bars closed back below that high. Only bars with
  `i + within <= last index` count (the follow-through is already known). None unless there are
  `lookback + n` closed bars (every bar of the window needs its full `n`-bar history), and None when a
  bar in that window has unusable prices. `lookback` must exceed `within` (ValueError). Mirror for
  short.
- `price_shock`: `|close[-1] - close[-1-n]| >= mult * atr_15m` over the last `n + 1` closed 1m bars
  (the window is counted in bars, not minutes). None when the ATR is unknown or not positive, when
  there are fewer than `n + 1` closed bars, or when the first or last of those `n + 1` bars has an
  unusable close (the closes between are not read). `mult` must be a finite number > 0 and `n` an int
  >= 1 (ValueError, checked before anything else). It stands in for the liquidation-cascade guard when no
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
def prior_day(bars_1d, now: float) -> tuple[float, float] | None       # (high, low) of the closed UTC day before now's day
def prior_week(bars_1w, now: float) -> tuple[float, float] | None     # (high, low) of the closed week before now's week
def period_open(bars_1d, now: float, tf: str) -> float | None           # open of the first 1d bar of now's week ("1w") or month ("1M")
def asia_range(bars_15m, now: float) -> tuple[float, float] | None     # 00:00-08:00 UTC today, from 08:00 UTC on
def breakout_levels(bars: BarStore, symbol: str, now: float, side: str, scfg: dict,
                    decision_tf: str = "5m") -> list[Level]
def target_levels(bars: BarStore, symbol: str, now: float, side: str, *,
                  decision_tf: str = "5m") -> list[Level] | None        # None = not enough history
def round_tick(px: float, symbol: str, scfg: dict) -> float
```

- `unmitigated_pivots`: pivots (6.2 rule) not exceeded by any later close (a high a later close went
  above is no longer resistance). A close exactly at the pivot does not take it out, and a forming bar
  neither confirms a pivot nor takes one out.
- `prior_day` and `prior_week` read only the bar of the period right before `now`'s: when that bar is
  missing, still forming or unusable the level is None, and an older day or week never stands in.
  `period_open` reads the open of the first 1d bar of the week (Monday) or month among the bars it is
  given, closed or forming (an open is fixed from 00:00); None when that day's bar is absent. It stays
  pure and reads any bar it is given: `target_levels` decides which bars existed at `now` (below).
  `asia_range` is known from 08:00 UTC on and needs at least 30 of the 32 quarters (up to two missing
  bars are a feed hiccup).
- **History is read as of a time.** Every read of the store goes through `BarStore.closed(symbol, tf, n,
  until=t)` (6.1): the bars closed by `t`, then the last n, so bars stored after `t` (a decision
  computed late, a replay) never shift a window. The only other read is the open of the 1d bar forming
  at `now` (`target_levels`, below).
- `breakout_levels(long)`: the levels **as they stood when the trigger bar `b` opened** (`b` is the
  last decision bar closed by `now`; signals pass `now = Setup.ts = tf_end(b.t)`), so `b`'s own prices
  never move the level it is tested against: the high of the `breakout_lookback_h` hours of decision
  bars before `b` (Donchian: `floor(breakout_lookback_h x 3600 / step)` bars, and only when every one
  of them is there, since a window with a hole could miss the real high), the high of the UTC day
  before `b`'s, today's Asia high (once `b` opened at or after 08:00 UTC), and unmitigated 1h pivot
  highs (3/3) from the last 200 1h bars closed by `b`'s open. Unknown levels are skipped. Mirror for
  short.
- **Order and ties**: both lists are sorted nearest-first in the trade's direction (ascending for a
  long, descending for a short). Equal prices keep the kind order of the `Level` comment above,
  except that `donchian` comes **last**, after every named level at the same price, so the named
  kind is the one a breakout credits (6.7's level bonus). Known limitation: signals take the first
  level of a tie, so a session level that shares its price with a 1h pivot (for example `asia_high`)
  is listed first and earns no +0.2.
- `target_levels(long)`: unmitigated 1h pivots (last 200 1h bars) and 4h pivots (last 100 4h bars),
  the prior day and week highs, the week and month opens, and the recent extremes (`recent_high`). The
  pivots and the prior day and week are read from the bars closed by `now`. The opens are read from
  those 1d bars plus the open (only the open) of the 1d bar **forming at `now`**: the one that opened
  strictly before `now` and had not closed by then, taken from the store's forming bar or, for a
  decision computed after that day closed, from the closed series. A 1d bar that opens at `now` is never
  read (at 00:00 the day's first trade has not happened yet), so at Monday 00:00 UTC `week_open` and on
  the 1st at 00:00 `month_open` are unknown and skipped; a late computation reads what an on-time one
  did. The recent extremes are taken **as of `b`'s open**, so `b`'s own wick never
  caps its room: the highest high of the last 24 1h bars with `tf_end <= b.t`, and the highest high
  of the day's bars before `b` (the 15m bars closed by `b.t` since 00:00 UTC of `b`'s day, plus the
  `decision_tf` bars of the quarter still open that closed by `b.t`; none until a decision bar of the
  day has closed before `b`; at midnight the day is the one `b` opens in). The recent extremes keep
  the room check honest when the nearest resistance is simply yesterday's or this morning's top
  rather than a pivot. None when fewer than 200 closed 1h or 100 closed 4h bars exist. Mirror for short
  (`recent_low`).
- Known limitations of `target_levels`: any other unknown level (a missing prior day or week, a
  missing open) is skipped, so the room may be overstated while history is incomplete. The prior day
  and week are read as of `now`, so at 00:00 UTC (Monday 00:00 for the week) they are the period
  that contains `b`, and `b`'s own wick can set `prior_day_high` or `prior_week_high`.
- `breakout_lookback_h` is at most 24 (section 4): `breakout_levels` reads exactly the window,
  `closed(symbol, decision_tf, n, until=b.t)`, and with 1m decision bars a day (1440 bars) fits in the 1m
  store's 1500 bars with room for the bars stored after `b` (a snapshot reads up to 1451 1m bars, 6.6, so
  a decision recomputed about an hour or more after its bar closed can no longer be reproduced, 6.21).
- signals builds its reclaim levels from `prior_day`, `asia_range` and the 15m swings itself (6.7); it
  imports `prior_day`, `asia_range`, `breakout_levels`, `target_levels` and `round_tick` from this module.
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
  calendar is fresh (possibly empty), None when it was never fetched, is stale or could not be read, and
  when `now` is at or past the end of the New York days its last answer covered (normally from Saturday
  00:00 New York until the new week's answer arrives: an expected None, not an outage; revision 2.5).
  Source order: a list -> `forexfactory` (an empty list means fresh with nothing in range: no blackout,
  `next_*` None); None -> the static file when its span covers `now` (`file`); else the **fixed US
  data windows** `events.fixed_windows_et` (weekdays 08:25-08:50 and 13:55-14:45 America/New_York,
  `fixed_windows`). It returns `{"blackout": bool, "next_title", "next_ts", "minutes_to_next", "kind",
  "source": "forexfactory" | "file" | "fixed_windows"}`; `next_ts` is the start of the next window (an
  event's time minus its "before" minutes), `minutes_to_next` is 0 inside a window. With fixed
  windows, `blackout` is True inside a window and `next_*` describe the next window. Missing calendar
  data therefore blocks the busiest minutes instead of trading through them (rule 2).
- `events.fixed_windows_et` is never empty: settings validation (section 4) refuses `[]`, which would
  switch this fail-closed fallback off. Each window is `["HH:MM", "HH:MM"]` in America/New_York, times
  00:00-23:59, an end may be `24:00` (the end of the day; a start may not), and the start comes before
  the end.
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
    venue: str                            # the only field without a default
    last_trade_ts: dict[str, float]       # default {}
    ctx: dict[str, deque]                 # default {}; symbol -> deque[MarketCtx], last 2 h, one per poll
    settled: dict[str, tuple[float, float, float]]   # default {}; symbol -> (ts, rate, interval_h) of the last settlement
    book: dict[str, BookSnapshot]         # default {}
    liq: dict                             # default {}; (source, symbol, side) -> deque of (bucket_t, usd), 5-min buckets, 6 h
    liq_since: dict[str, float]           # default {}; source -> connected since (hub.liq_sources(), 6.14)
    events: dict | None                   # default None
    news: dict[str, dict] | None          # default None; symbol -> NewsMonitor.features()
    polymarket: dict | None               # default None
    stale_extra: set[str]                 # default set(); e.g. "venue_switch"
def snapshot_inputs(state: InputState, symbol: str, now: float, pcfg: dict) -> dict   # keyword args for build_snapshot
def build_snapshot(symbol: str, now: float, bars: BarStore, pcfg: dict, baseline: VolumeBaseline | None, *,
                   ctx: MarketCtx | None = None, oi_1h_ago: float | None = None,
                   funding_settled: tuple[float, float, float] | None = None,
                   book: BookSnapshot | None = None, liq: dict | None = None,
                   events: dict | None = None, news: dict | None = None,
                   polymarket: dict | None = None, stale: Sequence[str] = ()) -> Snapshot
def htf_bias(trends: dict[str, TrendState], weights: dict[str, float]) -> tuple[float | None, float]   # (bias, coverage)
def exit_inputs(bars: BarStore, symbol: str, event: dict | None = None, *,
                pcfg: dict | None = None) -> ExitInputs
def readiness(bars: BarStore, symbol: str, pcfg: dict, baseline: VolumeBaseline | None, *,
              now: float | None = None) -> list[str]
```

Every `InputState` field after `venue` has a default (`{}` for the maps, `set()` for `stale_extra`,
None for `events`, `news` and `polymarket`), so `InputState(venue=v)` is a complete empty state (a venue
switch starts from one, 6.14). The functions read `pcfg` laid over `PERPS_DEFAULTS` the way
`config.merge` does: a nested map (`trend_ema`, `trend_weights`, `liq_climax_floor_usd`,
`stale_after_s`) is merged key by key, so a partial settings dict keeps every other default (one custom
trend pair never drops the weekly EMA 10/20). A `now` that is not a finite number raises `ValueError`
(in `snapshot_inputs`, `build_snapshot` and `readiness`), a symbol the BarStore does not hold raises
`KeyError`, and a `decision_tf` other than `1m`, `5m` or `15m` raises `ValueError`.

`snapshot_inputs` rules (one function for the engine and the backtester):

1. A trade time, a ctx sample or a book counts only when its time is a finite number no more than 300 s
   after `now` (a venue clock that far ahead is a bad row, `feeds.base.MAX_FUTURE_S`) and it is not for
   another symbol (a ctx or book that names another symbol is ignored). `trades`, `ctx` and `book` are
   stale when nothing counts or when `now - ts > stale_after_s[kind]` (an age of exactly the limit is
   still fresh); `ctx` uses the newest sample that counts (on a tie, the one appended last). Stale inputs
   are passed as None or `{}` and named in `stale`. The calendar, headline and Polymarket digests are
   aged by their monitors (6.15), which hand over None when stale: an `events` that is None or empty is
   named `calendar`, an empty `news[symbol]` `headlines`, an empty `polymarket` `polymarket`. The names
   in `state.stale_extra` are added as they are.
2. `oi_1h_ago` = the open interest of the sample from the **same source** whose ts lies in
   `[now - 3660, now - 3540]` (the sample nearest an hour ago, the older one on a tie), else None.
3. `funding_settled` = `state.settled[symbol]` (the rate actually applied at the last settlement).
4. Liquidations: a source counts only after it has been connected for the last 6 hours
   (`liq_since[source] <= now - 21600`), and the totals use only counted sources; a counted source with
   no rows gives known zeros. A source leaves `liq_since` when its stream disconnects and comes back with
   the reconnect time (the engine copies `hub.liq_sources()`, 6.14, 6.21), so its 6 hours start again.
   No counted source: `liq = {}` and `liquidations` is stale. Liquidations have no age limit:
   `stale_after_s` has no `liquidations` key, and settings that set one are refused (section 4).
5. `bar_1m` and `gap` need the BarStore, so `build_snapshot` adds them (`snapshot_inputs` never names
   them): `bar_1m` is stale when no 1m bar has closed by `now` or `now - (last.t + 60) >
   stale_after_s.bar_1m`; `gap` while the BarStore holds an unfilled 1m gap that ended before `now` and
   within the last 60 minutes (a gap is recorded when the minute after it begins, so one ending at or
   after `now` was not known at `now`; the hole leaves the decision bars, and entries resume; health
   lists unfilled gaps of the last 24 hours).
6. Backtest ctx: `MarketCtx(symbol, now, "history", open_interest=` the metrics row with `known_at <=
   now`, `funding_rate=None)`; `funding_settled` from the funding history. Mark, index, mid and book
   stay None.
7. Backtest InputState: `last_trade_ts[symbol]` = `bar.t + 60` of the last replayed 1m bar, so
   `trades` and `bar_1m` are fresh at every decision whose bar's last minute had a bar. When that minute
   had no trades, `trades` is stale (60 s old against a 30 s limit) and the decision is blocked, as it is
   live, where the last trade is at least as old. ctx is set at each decision (rule 6); book,
   liquidations, headlines and polymarket are never set, so they are stale and named in `stale`, as a
   live engine without those feeds would be. Nothing in the backtest reads a value from the future.

`build_snapshot` reads, per timeframe, the last n bars that had closed by `now` (the close-time cut of
`BarStore.closed(until=)`, 6.1, made on the series itself): a bar or a forming minute that opens at or
after `now` is the future and is ignored, so a snapshot computed late, with bars stored after `now`,
equals the one computed on time (6.21). It also names stale what the caller left out: `ctx`, `book`,
`liquidations` (a missing or unusable `liq` digest), `headlines` and `polymarket` when that argument
is None or empty, `calendar` with the fail-closed state (below), and `bar_1m` and `gap` (rule 5). A
`ctx` or `book` for another symbol is ignored.

Snapshot fields (fixed):

- `price`: the last trade price: the forming 1m close when that minute began before `now`, else the
  last 1m close closed by `now`. `venue`: the bar venue.
- `trends`: a `TrendState` for every timeframe (1w with `trend_ema["1w"]` and strength from ATR(10),
  6.2).
- `atr`: ATR(14) for `{decision_tf, 15m, 1h, 4h, 1d}`.
- `vwap_24h`: `rolling_vwap(bars_1m, 1440, 10)` (the closed 1m bars inside the last 24 hours, at least
  1430 of them); used for extension and pullbacks. `session_vwap`: since 00:00 UTC, display only, None
  for the first 240 minutes.
- `flow`: `{"buy_ratio_5m", "buy_ratio_15m", "buy_ratio_1h", "cvd_slope_30m"}` from closed 1m bars.
- `volume_z`: `baseline.z(end, volume)` of `indicators.rolling_volume` of the last three closed 5m bars:
  the volume of the 15 minutes that end at the decision, against the same 15 minutes on earlier days.
  None when those three bars are not consecutive, when they do not end at `align(now, "5m")` (an older
  15 minutes is never scored), or when the baseline has too few samples.
- `oi_change_1h`: `(ctx.open_interest - oi_1h_ago) / oi_1h_ago`, a fraction.
- `price_change_1h`, `price_change_24h`: fractions from closed 1m bars: the last close against the
  close of the newest bar that opened at or before `last.t - 3600` (`- 86400`), accepted only when it
  opened at most 600 s before that time (an older close is not that moment's price); else None. So
  `price_change_24h` needs 1441 closed 1m bars, and a snapshot reads up to 1451 (a day plus the slack).
- `funding_8h`: the last **settled** rate normalised to 8 hours (live and in a backtest), only from a
  settlement whose ts is at or before `now`; `funding_now_8h`: the rate accruing now, display only.
- `book_imbalance`, `spread_frac`: from the book. Book imbalance is journaled, not scored, until a
  recorded book history makes it testable.
- `liq`: `{}` unless counted sources exist; else `{"long_usd_5m", "short_usd_5m", "long_usd_15m",
  "short_usd_15m", "long_usd_1h", "short_usd_1h", "avg_15m_6h_long", "avg_15m_6h_short", "climax"}`.
  The windows are whole 5-minute buckets that ended by `now` (the bucket holding `now` is still filling
  and never counts): 5m is the last bucket, 15m the last 3, 1h the last 12, and `avg_15m_6h_*` is the
  total of the last 72 buckets divided by 24. `climax`: the last 5 minutes' total, long and short
  liquidations counted together, is above 0, at least 3 x the average 5-minute total of the last 6 hours
  (`avg_15m_6h_long + avg_15m_6h_short`) and at least `strategy.liq_climax_floor_usd[symbol]` (0 when the
  symbol has none). A digest passed to `build_snapshot` with a total missing, not finite or negative is
  unavailable (`{}`), never zero, and its `climax` is recomputed from its totals.
- `cascade`: True when `liq.climax` is True or `regime.price_shock` is True; False when both are known
  and false (or price shock is known false and liquidations are unavailable); None when price shock is
  unknown.
- `regime`: `regime.classify`. `bias`, `coverage`: `htf_bias`. `structure_15m`:
  `indicators.structure` on 15m.
- `events`: `EventCalendar.state` (never `{}`). A state whose `blackout` is a bool is a known state and
  is used as given, whatever its source: the fixed-window fallback (`fixed_windows`, 6.5) is known and
  never makes `calendar` stale. Only a missing or unreadable state fails closed: when the caller passes
  None, `{}` or a mapping without a bool `blackout`, `build_snapshot` uses the fail-closed state
  `{"blackout": True, "next_title": None, "next_ts": None, "minutes_to_next": None, "kind": None,
  "source": "none"}` and adds `calendar` to `stale`, so a missing event state blocks entries instead of
  allowing them. `news`, `polymarket`: `{}` when unavailable; otherwise the digests of 6.15 (`news`:
  `count_1h, sentiment_1h, security_alert, top`; `polymarket`: one list per group plus `fed_cut_next`,
  `fed_cut_d24h`).
- `stale`: each name once, in the order `trades, bar_1m, ctx, book, liquidations, calendar, headlines,
  polymarket, gap, venue_switch`, then any other name (from `stale_extra`) sorted. `snapshot_inputs`
  names the ones of rules 1 and 4, `build_snapshot` adds `bar_1m`, `gap` and the names for what the
  caller left out (above).
- `readiness`: `readiness(bars, symbol, pcfg, baseline, now=now)`, the unmet requirements of section 5
  as of `now`, from the same tails as the rest of the snapshot.

`readiness(bars, symbol, pcfg, baseline, now=t)` lists section 5's unmet requirements, `[]` when the
symbol is ready. With `now`, only bars closed by `now` count, exactly as in `build_snapshot`, so a store
filled further ahead never changes an earlier answer; a `now` that is not a finite number (a bool or a
str included) raises `ValueError`. With `now=None`, it judges as of the newest close of any timeframe in
the store. Each item is a short phrase without the "not ready: " prefix (signals adds it, 6.7), in
table order: `24h VWAP n/1430 bars`, `taker flow n/60 bars`, `{tf} trend n/need bars` for 5m, 15m, 1h,
4h, 1d and 1w, `{tf} ATR n/141 bars` for the decision_tf, 15m, 1h, 4h and 1d, `1h ADX n/155 bars`,
`room check n/200 1h bars`, `room check n/100 4h bars`, `volume baseline n/5 days` (the earlier-day
samples of the slot that ends at `align(now, "5m")`; the minimum is the baseline's `min_samples`),
`prior day level 0/1 bars` and `prior week level 0/1 bars`.

`htf_bias`: numerator = `sum(w * dir * (0.5 + 0.5 * strength))` over **known** weighted timeframes;
denominator = the sum of **all** weights; `coverage` = known weight / all weight; bias None when
coverage is 0. A missing timeframe pulls the bias toward 0 instead of handing its weight to the rest.

`exit_inputs` (closed bars only, the same live and in a backtest; it reads the store's newest closed
bars, without `until`): `atr` = ATR(14) of 5m, 15m, 1h and 4h (the last 141 bars of each);
`swing_low_15m` / `swing_high_15m` = the latest confirmed 15m swing (left = right = 2) among the last 192
15m bars, or None; `trend_1h` = the 1h trend direction with the 1h EMA pair of the settings
(`strategy.trend_ema["1h"]` when set, else `ema_fast` / `ema_slow`; the defaults when `pcfg` is None),
the same pair as the snapshot's 1h trend, so an exit never reads another trend than the entry did, or
None when unknown; the engine and the backtester pass `pcfg`; `minutes_to_event` and `event_kind` from the
event state, **only when its source is `forexfactory` or `file`** (minutes until the next high-impact
window starts, 0 inside one; None when none is known). With fixed windows or the fail-closed state both
are None: fixed windows block entries and never move a position (6.5). The caller computes it once per
symbol per closed 1m bar, after the bar is in the store, with the event state for `bar.t + 60`.

Shared per bar close (rule 8): `build_snapshot`, `exit_inputs` and the windows signals and levels read
keep each indicator value on its `BarSeries` (`memo`), keyed by the exact fixed window the indicator
reads (its first and last bar and its length), so the snapshot, the exits and every book read one
computation per window, and a 15m or 1h value is recomputed only when that timeframe closes a bar. The
values are exactly those of the plain indicators on the same tails; a new bar, a refused late bar, a
cleared gap or a new store (a venue switch, a restart) can never be served an older value.

### 6.7 signals.py — the owner's method, made explicit

```python
class Strategy:
    def __init__(self, strategy_cfg: dict, risk_cfg: dict, costs: dict, decision_tf: str = "5m", *,
                 tz: str | None = None)
    def evaluate(self, snap: Snapshot, bars: BarStore) -> list[Setup]
def passes_variant(setup: Setup, snap: Snapshot, strategy_cfg: dict, tz: str) -> Reject | None
```

The owner trades momentum with the higher-timeframe trend, reads the wicks and who is buying, puts the
stop where the idea is wrong and the loss affordable, and follows the price with the stop once it
pays. `evaluate` returns a Setup whenever a trigger fired on the last closed decision bar `b`, blocked
or not, so the journal and the shadow run can say what each filter did. `Setup.ts = tf_end(b.t)`.
Several kinds may fire for one side; each is its own Setup. `strategy_cfg` is the base strategy
section; `risk_cfg` (the base risk section) supplies `min_stop_pct` and `max_cost_share`; `costs` is
`pcfg["costs"]`, for the cost floor. `Setup.atr` = ATR(14) of 15m. `decision_tf` may be any key of
`TF_SECONDS` (`ValueError` otherwise; settings allow 1m, 5m and 15m). `tz` is the zone of the volume
baseline's slots, `volume_baseline.tz` or else `pcfg["timezone"]`; the engine and the backtester pass it,
and the volume reason then names the slot it was compared in (below). A `tz` that is not a non-empty
str raises `ValueError` ("tz must be an IANA time zone name, got ...") when the Strategy is built, and a
name the zone database does not know raises "unknown time zone ...", not at the first setup hours later.

`b` is the last decision bar closed by `align(snap.ts, decision_tf)`. Every bar `evaluate` reads goes
through `BarStore.closed(symbol, tf, n, until=t)` (6.1), `t` being the decision time, or `b`'s open for
the levels as they stood before `b`, so a decision recomputed late, with bars stored after it, finds the
same setups as on time. A window with a missing bar is unknown and is never bridged. With 1m decision
bars and `breakout_lookback_h` 24 the longest window is 1441 decision bars (the Donchian base plus `b`).

**Triggers** (decision timeframe `D`, last closed bar `b`, the bar before it `p`):

- *breakout* (long): the nearest level `L` from `levels.breakout_levels` with `p.c <= L < b.c`, and
  `b.c > b.o`. A Donchian level also needs a **base**: at least 2 touches (a bar high within `0.25 x
  ATR(15m)` of `L`, at least 3 bars apart) inside the lookback, and a lookback range <= `base_max_atr x
  ATR(1h)`. Mirror for short. `Setup.level = L`, `level_kind` = the Level's kind.
- *pullback* (long): `structure_15m == +1` and the 1h trend +1; one of the last 3 `D` bars had its low
  within `0.3 x ATR(15m)` of EMA20(15m) or `vwap_24h` (whichever is the closer level below price);
  `b.c` above `p.h` and above EMA20(15m). `Setup.level` = the pullback low (the lowest low of the last
  4 closed 15m bars and the `D` bars since), `level_kind = "pullback"`. Mirror for short.
- *reclaim* (long): a level from exactly three, as they stood when `b` opened: the prior UTC day's low
  (`levels.prior_day` of the 1d bar closed by `b.t`), today's Asia low once the session is over
  (`levels.asia_range` of the 15m bars closed by `b.t`) and the latest confirmed 15m swing low (2/2)
  among the last 192 15m bars closed by `b.t`; never a Donchian or pivot level. The level is one that
  one of the last 3 `D` bars traded at least `0.2 x ATR(15m)` below, with `b.c` back above it (the
  highest such level; on equal prices the first of the three as listed), **and** a confirmation:
  `cvd_divergence(long)` is True, or the long liquidations of the last 15 minutes are above 0 and >= 2 x
  their 6-hour 15-minute average (when known). With no confirmation known there is no reclaim (fail
  closed). Mirror for short (the prior day's high, the Asia high, the latest 15m swing high).
  `Setup.level` = the reclaimed level.
- *donchian* (the first draft's breakout, for the `loose` book): `b.c` above the highest high of the
  `breakout_lookback` (12) `D` bars before `b`, and `b.c > b.o`. Mirror for short.
- *swing* (revision 2.9, the `swing` book's entry): the 4h bar that closed at the last 4h boundary, when that
  boundary is at most 300 s before the decision, closed above the highest high of the `swing_lookback` (30) 4h
  bars before it. All 31 bars must be present and valid: a hole is never bridged. Mirror for short. `Setup.level`
  = that high, level kind `donchian_4h`. There is no volume, bar-direction or trend condition: the trend and the
  other filters stay blockers, which the swing book ignores. The trigger is read on every decision bar of those
  300 s with the same id, so one late or missing minute does not lose a signal that comes once in four hours.
- *swing1h* (revision 2.10, the `swing1h` book's entry): the same rule on 1h bars. The 1h bar that closed at the
  last 1h boundary, at most 300 s before the decision, closed above the highest high of the `swing1h_lookback`
  (120) 1h bars before it; all 121 bars present and valid. Mirror for short. Level kind `donchian_1h`. A coin can
  return both long-hold kinds on one decision; they are separate setups with separate ids, stops and books.

**Trigger ids** (one entry per id per book): breakout, reclaim, donchian, swing and swing1h
`f"{symbol}:{side}:{kind}:{round_tick(level)}"`; pullback `f"{symbol}:{side}:pullback:{round_tick(pullback
low)}"`. Book keeps used ids (6.11).

**Stops** (`Setup.stops`; `Setup.stop = stops["15m"]`, or the one stop of a long-hold setup: `stops["4h"]` for
swing, `stops["1h"]` for swing1h; the entry reference is `snap.price`). A setup holds only its kind's bases: `15m`
and `5m` for every intraday kind, `4h` for swing alone, `1h` for swing1h alone; `room_r` and
`features["stop_pct"]` follow.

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
  extreme `- 0.2 x ATR(D)`; floor `min_stop_pct x entry` only. The split is deliberate: the setup's 5m
  stop carries only the noise floor, and the cost part of `risk.stop_floor(..., "5m", ...)`
  (`max(min_stop_pct, cost_floor(costs, max_cost_share, spread)) x entry`, with the book's own
  `max_cost_share` and the live spread) is applied when the Book plans, by `widen_stop` (6.8, 6.11).
  Settings validation keeps `min_stop_pct` at or above the cost floor of every 5m-basis book, so the two
  agree at the default costs and differ only by the spread.
- `"4h"` (the `swing` book): `swing_stop_atr` (3.0) x ATR(4h) from the entry, on any swing setup and no other
  kind; floor `risk.stop_floor(entry, None, "4h", ...)` = `max(min_stop_pct, cost_floor(...)) x entry` (no 15m
  noise part: three 4h ATRs are far beyond it). No stop while ATR(4h) is unknown ("not enough history yet").
- `"1h"` (the `swing1h` book): `swing1h_stop_atr` (3.0) x ATR(1h) from the entry, on any swing1h setup and no
  other kind; the same floor, `risk.stop_floor(entry, None, "1h", ...)`. No stop while ATR(1h) is unknown.
- Mirror everything for short. A stop that cannot be computed is None (with a blocker for the default
  basis).

**Target and room**: `Setup.target` = the nearest level from `levels.target_levels` beyond `entry + 0.1
x ATR(1h)` in the trade's direction (pivots, prior day and week, period opens and the recent extremes
of 6.4). `room_r[basis] = |target - entry| / |entry - stops[basis]|` (the target lies beyond `entry`
by construction, so the room is never negative here; the Book's re-checks are signed, 6.11). Without
ATR(1h) there is no buffer: the nearest level beyond `entry` is the target. No level found among enough
history: open sky (`target` None, `room_r` = `inf`). Not enough history (`target_levels` returned
None): `room_r` None and the safety blocker `room_unknown`. A basis whose stop is None has `room_r`
None as well (its book rejects with `stop`, never `room_unknown`).

**Components** (each 0..1; `s` = +1 long / -1 short; `sbr(x)` = the buy ratio seen from the side,
`buy_ratio` for a long and `1 - buy_ratio` for a short):

- `trend = clamp(s * bias, 0, 1)` (0 when bias is None).
- `setup`: starts at 0.4. Breakout and donchian: +0.2 when `b` closed in its top 25% of range (bottom
  25% for a short), +0.2 when `b.v >= 1.5 x` the mean volume of the 20 bars before it, +0.2 for a
  prior-day or 1h-pivot level (by the chosen Level's kind, which for tied prices follows 6.4's order:
  a named level before `donchian`, `asia_high` before `pivot_1h`). Pullback: +0.2 for a rejection wick
  on `b` (lower wick >= 40% of range for a long), +0.2 when the pullback held EMA50(15m), +0.2 when the
  1h trend strength >= 0.5.
  Reclaim: +0.3 for CVD divergence, +0.3 for a liquidation spike. Then -0.3 when the **signed
  extension** `ext_atr = s x (price - vwap_24h) / ATR(1h)` > 1.5: how far price already ran *in the
  trade's direction* from the 24h VWAP, in hourly ATRs (a long below the VWAP is not extended).
  Unknown VWAP or ATR(1h): the penalty applies. Clamp 0..1.
- `flow` (kind-aware; unknown taker flow scores 0 with the reason "taker flow unavailable"): breakout
  and donchian: `0.7 x clamp((sbr(15m) - 0.5) / 0.05, 0, 1) + 0.3 x [sign(cvd_slope_30m) == s]` (full
  marks at 55% taker buys with CVD agreeing); pullback: `0.4 x clamp((sbr(dip) - 0.40) / 0.10, 0, 1) +
  0.6 x clamp((sbr(b) - 0.50) / 0.05, 0, 1)`, where the dip is the 3 `D` bars before `b` (the sellers
  were not aggressive, then buyers stepped in); reclaim: 1.0 with CVD divergence, else 0.5 with a
  liquidation spike, else 0. **When only some inputs are unknown**, the unknown part scores 0 (its
  penalty in full) and the known part keeps its points: breakout and donchian with `buy_ratio_15m`
  unknown score 0 whatever the CVD slope says (the slope alone earns nothing), and with the slope
  unknown keep their 0.7 part; a pullback scores each of its two parts on its own, and "taker flow
  unavailable" only when both are unknown; a reclaim without CVD (taker flow unknown) still gets 0.5
  from a liquidation spike ("Taker flow unavailable; the liquidation spike confirms").
- `participation` (kind-aware): breakout and donchian: `0.5 x clamp((volume_z + 0.5) / 2.5, 0, 1) + 0.5
  x [b.v >= 1.5 x mean(v of the 20 bars before)]`; pullback: `0.6 x [mean v(dip) <= 0.8 x mean v(the 12
  D bars before the dip)] + 0.4 x [b.v >= mean(v of the 20 bars before)]` (a quiet dip is the good
  case); reclaim: `clamp((volume_z + 0.5) / 2.5, 0, 1)`. An unknown volume_z scores 0 for its part.
- `positioning = 0.6 x oi_part + 0.4 x funding_part`. `oi_part`: 0.5 (known, neutral) when
  `|oi_change_1h| < 0.003` (whatever the price did, even when the price change is unknown) or
  `|price_change_1h| < 0.25 x ATR(1h) / price`; when OI moved but the price change, ATR(1h) or the price
  is unknown, 0; else 1 when `s x
  price_change_1h > 0` and `oi_change_1h > 0` (new positions on the trade's side), 0.4 when `s x
  price_change_1h > 0` and OI fell (a squeeze, weaker), 0 when `s x price_change_1h <= 0`. For a
  reclaim the last case differs: 1 when `s x price_change_1h < 0`, `oi_change_1h > 0` and `s x
  funding_8h <= 0` (the other side added into the sweep and is now trapped). Unknown input: 0.
  `funding_part`: 1 when `|funding_8h| <= 0.0001` or the other side pays, 0 when `s x funding_8h >
  funding_crowded_8h`, linear in between; unknown: 0.
- `context` starts at 1.0: regime `range` -0.4, `unknown` (or anything that is not a regime) -0.4,
  `trend` and `chop` no penalty; an opposing rejection wick on the last closed 15m bar (upper wick >= 50%
  of range for a long) -0.4; a recent failed breakout on `D` for this side -0.3. An unknown input applies
  its penalty in full: a missing last 15m bar -0.4, a failed-breakout check that cannot be made -0.3.
  Clamp 0..1.
- `score = sum(weights[k] x component[k])`, rounded to 0.1.

**Blockers** (`Setup.blockers`, code -> plain sentence; the Setup is still returned).

*Safety* blockers (`SAFETY_BLOCKERS`) apply to every book and cannot be ignored:

- `price_unknown`: price is None ("price unknown: no recent trade price").
- `stale`: `trades`, `bar_1m`, `gap` or `venue_switch` in `stale`. `Snapshot.stale` holds names, not
  ages, so the sentence names what is stale in that order: "data stale: trades", "data stale: trades,
  1m bars", with "a hole in the 1m bars" for `gap` and "the bar venue just switched" for
  `venue_switch`. Other stale names (ctx, book, liquidations, calendar, headlines, polymarket) never
  block here; their own rules decide.
- `not_ready`: readiness is not empty: "not ready: " and the first three items joined by "; ", followed
  by " and N more" when there are more than three ("not ready: 4h trend 120/255 bars").
- `coverage`: `coverage < min_htf_coverage` (0.8) ("higher timeframes unknown (coverage 0.67)"), or
  coverage unknown ("higher timeframes unknown (coverage unknown)").
- `room_unknown`: not enough history for the room check ("room unknown: not enough history for the
  levels ahead").
- `event`: `events.blackout`. Inside a blackout `minutes_to_next` is 0, so a calendar event reads
  "CPI window now: no new entries around high-impact releases" ("{kind} in N min: ..." when it is still
  ahead; kind `other` uses the event's title in place of the kind). A fixed window reads its title
  ("{title}: no new entries around high-impact releases", the title cut to 80 characters, "high-impact
  release window" when it has none). A missing event state, a mapping without a bool `blackout` or the
  fail-closed state (source `none`) reads "event calendar unknown: no new entries until it is known".
- `cascade`: `cascade` is True ("liquidation cascade in progress: wait for it to settle"), or None
  ("cascade guard blind: no liquidation feed and no price-shock data").
- `security`: `news_guard == "enforce"` and the symbol's news digest has `security_alert` set ("security
  alert: a hack, exploit or depeg headline about BTC in the last hour", 6.15).
- `no_stop`: the stop for the default basis could not be computed ("not enough history yet", or "no
  stop: the price is already through the level the stop would sit behind", "no stop: the floor puts the
  stop at or below zero", "no stop: price unknown").

*Filter* blockers (`FILTER_BLOCKERS`) apply unless a book lists their code in `ignore_blockers`:

- `bias`: `s x bias < bias_min` (0.40) ("against the higher-timeframe trend (bias +0.12)"), or bias
  unknown ("higher-timeframe trend unknown").
- `structure`: `structure_15m != s` ("15m structure is not up"), or unknown ("15m structure is unknown").
- `daily`: the 1d trend is known and equals `-s` ("the daily trend is down").
- `regime`: the regime is not in `allowed_regimes[kind]` ("ranging (ADX 15): breakouts need a trend").
- `extension`: `ext_atr > max_extension_atr` (2.5), or `ext_atr` unknown ("too extended: 2.8 hourly
  ATRs above the 24h VWAP", "extension unknown: 24h VWAP not ready").
- `chase`: a breakout or donchian entry more than `chase_atr x ATR(15m)` beyond `L` ("chasing: 0.9 ATR
  past the level"); with the price or ATR(15m) unknown, `price_unknown` or `no_stop` already blocks.
- `funding`: `s x funding_8h > 2 x funding_crowded_8h` ("funding crowded: +0.12%/8h"). This filter
  fails open: with `funding_8h` unknown it does not block. Unknown funding still never helps: the
  positioning component scores its funding part 0.

The room check depends on the stop basis, so `passes_variant` applies it per book.

**Reasons**: one short plain line per component, for example "Higher timeframes up: 1w ▲ 1d ▲ 4h ▲ 1h
▲ 15m ▲ (bias +0.82)", "5m closed above yesterday's high 98,450 on 1.7x volume", "Buyers took 58% of
taker volume over 15m", "Volume -2.8σ for a Wednesday 05:10 PT", "OI +1.2% in 1h with price up: new
longs", "Funding +0.004%/8h: not crowded", "Trending (ADX 27)", "3.1R of room to 99,900". The volume
reason names the baseline slot that `volume_z` was read in: the 15 minutes that end at
`align(snap.ts, "5m")`, named by the local day of their last second and the local time they end (24:00
at local midnight), in the Strategy's `tz`; "PT" for America/Los_Angeles, else the zone's abbreviation
(an offset such as "+04" for a zone without letters). Without `tz` it reads "Volume +1.8σ vs the same 15
minutes on earlier days", and with `volume_z` unknown "Volume vs earlier days unknown".
`features` digest: `bias, coverage, room_r, ext_atr, buy_ratio_15m, cvd_slope_30m, volume_z,
oi_change_1h, funding_8h, regime, spread_frac, stop_pct (per basis), level, level_kind, cascade,
news_count_1h, news_sentiment_1h, fed_cut_next, fed_cut_d24h, target_kind` (the four news and Polymarket
keys from `snap.news["count_1h"]`, `snap.news["sentiment_1h"]`, `snap.polymarket["fed_cut_next"]` and
`snap.polymarket["fed_cut_d24h"]`, None when unavailable; `target_kind` is the target Level's kind, None
for open sky or an unknown room, and names the level in the `room` sentence of `passes_variant`).
`stop_pct` maps each basis to the setup's stop distance as a fraction of the
entry reference, for example `{"15m": 0.0062, "5m": 0.0031}` (None for a basis without a stop). The
ShadowBook adds `"books"` to the features it records (6.11); `stats` reads the base book's own
`stop_pct` there first and falls back to this digest (6.13).

**passes_variant** (in order, the first failure wins; returns None when the setup passes):

1. any safety blocker -> its code and sentence, in the order of the list above (`price_unknown`,
   `stale`, `not_ready`, `coverage`, `room_unknown`, `event`, `cascade`, `security`, `no_stop`);
   then any blocker code that is neither a safety nor a filter code (the first in sorted order): no book
   knows how to waive it, so it refuses like a safety blocker and `ignore_blockers` cannot lift it;
2. any filter blocker not in `ignore_blockers` -> its code and sentence, in the order `bias, structure,
   daily, regime, extension, chase, funding`;
3. kind not in `kinds` -> `kind`;
4. the book's `stop_basis`: `stops[basis]` None -> `stop` ("no stop for this basis"); `room_r` None ->
   `room_unknown`; `< min_rr` -> `room` ("only 1.4R of room to the 1h level at 98,950": the level named
   from `features["target_kind"]`, such as "yesterday's high" or "the week open", else "the next
   level"; the room floored to 0.1R);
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
  `(entry + margin/qty) / (1 + mmr)`. Requires `L >= 1` and `0 < mmr < 1/L` (and `margin` with
  `qty`, both or neither). The result is clamped at `>= 0`: a long whose margin covers the whole
  notional is never liquidated, and its liquidation price is `0.0`.
- `cost_frac` = `2 x taker_fee + (entry_slippage_bps + stop_slippage_bps) / 1e4 + (spread or 0)`;
  `cost_floor(costs, share, spread)` = `max(0, (cost_frac / share - (2 x taker_fee + stop_slip)) x
  1.02)`: the smallest stop distance (a fraction of the price) at which the modelled costs are at most
  `share` of the planned loss, with 2% headroom. Both live in `config.py` (settings validation uses
  them) and `risk.py` re-exports them.
- `stop_floor`: basis `"15m"`: `max(min_stop_pct x entry, stop_min_atr x atr_15m, cost_floor(costs,
  max_cost_share, spread) x entry)`, None when `atr_15m` is None; basis `"5m"`: `max(min_stop_pct,
  cost_floor(costs, max_cost_share, spread)) x entry`. The settings passed are the caller's: the
  Strategy passes the base sections, a Book its own. The Strategy calls it for the 15m basis only: its
  5m stop is floored at `min_stop_pct x entry` alone, and the 5m floor with its cost part (the book's
  `max_cost_share` and the live spread) is applied by the Book's `widen_stop` when it plans (6.7, 6.11).
- `widen_stop`: the stop moved out (never in) so that `|ref - stop| >= stop_floor(...)`, measured from
  `ref`; None when the stop or the floor is unknown (no usable `ref`, or no ATR(15m) on the 15m basis).
  The Book treats None as a skip and never passes it on as a stop (6.11). A stop already on the wrong
  side of `ref` is returned unchanged (`plan_trade` rejects it).
- `open_risk(pos)`: what the position still loses if its current stop fills now, net: `stop_fill =
  stop x (1 - s x stop_slip)`; `max(0, qty x s x (entry - stop_fill) + qty x stop_fill x taker_fee +
  fees_paid + funding_paid)` (the open qty's unallocated entry fees and funding count; realized partials
  are already in the day's net). A position riding beyond its costs has open risk 0. A corrupt row
  (a field that is not finite, an entry or stop at or below zero, a negative qty) has open risk
  `inf`, so no check ever reads it as safe: the gate then refuses new entries (`cluster` and
  `daily_loss` below) until it is known.
- `plan_trade` (`price` overrides `setup.entry` as the reference and `stop` overrides
  `setup.stops[basis]`; the Book uses both to plan with a widened stop and to re-plan at the actual
  fill):
  1. `stop = stop if given else setup.stops.get(basis)`; None -> Reject `stop` "no stop for this basis";
     a stop that is not a positive finite number -> Reject `stop` "the stop price is not a usable number".
  2. **Cap**: with `risk_by_score` non-empty, the highest band whose min score <= `setup.score` (below
     the first band, or an unknown score -> Reject `band` "score below the lowest risk band"); else
     `max_loss_usd`.
  3. **Leverage candidates**: `size_mode == "fixed"`: `[leverage]` (over the symbol's maximum -> Reject
     `leverage` "10x is over the 5x limit", never clamp). `"fit_leverage"`: `leverage_ladder`
     (descending), skipping rungs above the symbol's maximum; when every rung is above it -> Reject
     `leverage` "every rung of the leverage ladder (20x, 10x, 5x) is over the 3x limit".
     `"fit_margin"`: `[leverage]`, then step 6.
  4. `ref = price if given else setup.entry`; a `ref` that is missing, not finite or not positive ->
     Reject `price_unknown` "price unknown: there is no usable price to size the trade from" (a modelled
     fill that is not usable, from a broken spread, is `price_unknown` too). For each candidate `L`, in
     order: `slip = 0 if maker_entry else entry_slippage_bps / 1e4 +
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
       `in_event=True` stays fail-closed: the stop fill then carries the event slippage, so a stop the
       floor allows can be refused as `cost`, by design. The Book never plans an entry inside an event
       window and never passes `in_event=True` when it re-plans at the fill (6.11).
     - the stop must sit between the fill and `liq` with `|fill - stop| <= |fill - liq| / liq_buffer`,
       `planned_loss <= cap` (except `fit_margin`, which sizes down to the cap in step 6 instead), and
       `notional >= min_notional_usd`; otherwise try the next rung.
     The first rung that passes is the plan. If none passes, the last rung's failure: `loss_cap` "stop too
     wide for a $15 loss even at 5x" (fit_leverage) or "planned loss $18.40 is over the $15.00 cap"
     (fixed), `stop` "stop beyond half way to liquidation", or `notional`.
  5. The Plan keeps `cost_usd`, `cost_r`, `cap`, `leverage`, `basis` and `maker`.
  6. `fit_margin` only (no default book uses it): scale qty, notional, margin and fees by `min(1, cap /
     planned_loss)`; Reject `notional` when the notional falls below `min_notional_usd`.
- **Leverage bands at the default costs** (cap $15, margin $100, fit_leverage, no spread known; the
  same for BTC, ETH and SOL). Measured from the decision price, as the stop floor is: a long plans at
  20x up to a 0.5807% stop, 10x up to 1.3316%, 5x up to 2.8334%; wider is `loss_cap` (a short: 0.5793%,
  1.3284%, 2.8266%). Measured from the fill these edges are 0.6006%, 1.3514% and 2.8529% for a long
  (0.5994%, 1.3486%, 2.8471% for a short), about `cap / (margin x L) - 0.15%`: the 0.60/1.35/2.85%
  bands that 6.13 reports. The cost floor (`stop_floor`) is 0.5406% for the base book's 15m stops; a
  raw stop under 0.5084% (long) would fail the cost guard, which is why stops are widened first. For
  `stop5m` (`max_cost_share` 0.45) the cost floor is 0.2323%, so its `min_stop_pct` of 0.25% sets its
  floor, and its rungs have the same edges. Any stop under 0.25% from the fill (about 0.23% from the
  decision price) is Reject `stop`. The owner's 10x/20x habit therefore holds for normal stops, and 5x
  is what a wide, uncertain stop gets. Books are compared in R first, dollars beside (section 7),
  because leverage changes dollars, not R.
- `RiskGate.allow` (per book; `pending` = that book's queued **entries** only, which count as open; the
  Book never passes closes; returns None when allowed):
  1. one position or pending entry per symbol -> `symbol_open`;
  2. `max_open_positions` and `max_same_direction` over open plus pending -> `max_open`,
     `same_direction`;
  3. **cluster risk**: `open_risk` of same-direction positions plus same-direction pending planned
     losses plus `plan.planned_loss` <= `cluster_risk_usd` (30: two full-risk trades in one direction; a
     riding position frees its share) -> `cluster`; a sum that is not finite (a corrupt row) -> `cluster`
     "the risk already on longs cannot be worked out";
  4. **daily loss with open risk**: `day_net - all open risk - pending planned losses -
     plan.planned_loss >= -daily_loss_usd` (45), where `day_net` is the realized net of the local day
     -> `daily_loss`; an unknown `day_net` or open risk -> `daily_loss` "today's result or the open risk
     is unknown: no new entries until it is known";
  5. cooldown: a position on the same symbol and side closed as a **loss** (`r_multiple <= -0.25`, or a
     negative net when R is unknown; scratches never count) less than `cooldown_after_loss_min` ago ->
     `cooldown`;
  6. losing streak: the last `losing_streak_pause[0]` finished positions, scratches skipped, were all
     losses and the last closed less than `losing_streak_pause[1]` minutes ago -> `streak`. Here a loss
     is the position's `outcome` (`r_multiple < -0.05`, by net when R is unknown), a lower bar than the
     cooldown's -0.25R.
  A pending entry whose side is unknown counts as the same side; one without a usable plan counts at
  the largest cap the book can use (`max_loss_usd` or its highest `risk_by_score` cap). The gate reads
  the book's recent finished positions in one bounded batch (`4 x losing_streak_pause[0]`, at least 50
  and at most 1000). Free margin is checked by the broker (`margin`).
- `RiskGate.status(broker, now)`: one plain line for the desk about blocks that stop **every** new
  entry, "" when none: the losing-streak pause first ("paused after 3 losses in a row until 14:30
  PDT": the local time zone's abbreviation, PST or PDT, the minute rounded up, the weekday added when
  the pause ends on another local day, and "paused after a loss" when the pause needs one loss), then
  "new entries paused: today's result or the open risk is unknown", else the daily limit when
  `day_net - all open risk <= -daily_loss_usd` ("daily loss limit: -$38.20 realized, $9.00 at risk of
  $45"). Per-symbol blocks (cooldown, symbol open) are not listed.

### 6.9 exits.py

```python
class ExitManager:
    def __init__(self, exits_cfg: dict, costs: dict)
    def on_bar_close(self, pos: Position, bar: Bar, xin: ExitInputs, now: float) -> list[Action]
    def breakeven_stop(self, pos: Position, *, slip_mult: float = 1.0) -> float
```

`costs` must hold `event_slip_mult` (at least 1, and `stop_slippage_bps / 1e4 x event_slip_mult` under
100%); `config.py` supplies 3.0, so only a hand-built costs dict can miss it (ValueError).

Called once per closed 1m bar per open position, **after** the broker checked that bar (stop,
liquidation, partial; the broker already updated the water marks with `bar.h`/`bar.l`). It **never
changes the position**; it only returns actions, and the Book applies them through the broker, which
saves every change. `now = bar.t + 60` live and in a backtest. `atr_trail = xin.atr[trail_tf]`
(`trail_tf` is one of 5m, 15m, 1h and 4h), `atr_15m = xin.atr["15m"]`.

1. `fav_r = s * (high_water - entry) / r_dist`; `cur_r = s * (bar.c - entry) / r_dist`. A position is
   **proven** when `pos.trail_active or pos.breakeven_done`: the trade paid enough to earn a trail or a
   real breakeven (a stop moved for an event does not count).
2. **Event policy** (`xin.minutes_to_event` is not None and <= `event_exit_min`; only a real calendar
   sets it, 6.5; a negative value, a window already started, counts as inside): `event_policy ==
   "flatten"` -> `close("event")`; `"protect"` -> in a book with a breakeven at all (`breakeven_at_r`
   not None; `no_be` never moves its stop to breakeven, event protect included), when `fav_r >= 0.5`,
   breakeven is not done and `pos.meta` has no `event_protect`, propose the event breakeven stop
   `breakeven_stop(pos, slip_mult=event_slip_mult)` (reason `stop_breakeven`): a stop-out there inside
   the window, where a stop fill slips `event_slip_mult` times as far, nets about zero. The `flag`
   action `event_protect` goes out only with a valid proposal (better than the current stop and
   strictly on the losing side of `bar.c`), also when a tighter candidate wins the move; while that
   stop would sit at or beyond the close, nothing is proposed or flagged and the protection is tried
   again on the next bar. The broker sets `pos.meta["event_protect"]` and leaves `breakeven_done`
   False. `"hold"` -> nothing.
3. **Max hold**: limit = `max_hold_trailing_h` when proven, else `max_hold_h` (None = no limit); `now -
   opened_at >= limit` -> `close("time")`. The base 12 hours for proven positions is the owner's "let
   winners ride", tested against the `quick` book (4 hours) and the `ride` book (48 hours).
4. **Laggard exit** (optional, off in base): `time_stop_h` set, `now - opened_at >= time_stop_h`,
   `cur_r < time_stop_min_r` and not proven -> `close("time")`. Always on current R, never on the best
   excursion.
5. **Breakeven**: not done, `breakeven_at_r` not None, `s * (high_water - entry) >= max(breakeven_at_r *
   r_dist, breakeven_min_atr * atr_15m)` (unknown ATR: not yet), and, when `breakeven_needs_swing`, a
   confirmed 15m swing low above entry (long; mirror for short); in a book with `be_after_partial`, only
   after the partial filled. Candidate stop = the better (for the trade) of `breakeven_stop(pos)` and
   `swing_low_15m - 0.1 * atr_15m` (the swing price only when the swing is known); when the better one is
   not valid (at or beyond the close, or not better than the current stop), the other one is used. Reason
   `stop_breakeven`; also a `flag` action `stop_breakeven` (the broker sets `breakeven_done`), but only
   when the stop after this call sits at or beyond `breakeven_stop(pos)`: through its own candidate, a
   tighter winning candidate, or an earlier move (an event protect or a flip). Never while the stop is
   still short of breakeven, where the position would count as proven while it is still fully at risk. An
   earlier `event_protect` move does not count as done.
6. **Trail**: `fav_r >= trail_after_r` and `atr_trail` known. `chandelier`: `dist =
   max(trail_atr_mult * atr_trail, min_trail_atr * atr_15m, min_trail_r * r_dist)` (with
   `flip_tighten_atr` in place of `trail_atr_mult` once flipped); candidate `high_water - s * dist`.
   `swing`: candidate `swing_low_15m - 0.25 * atr_15m` (long). The trail waits while an ATR(15m) its
   distance needs is unknown (`min_trail_atr` above 0, or the swing mode), and the swing mode while the
   swing is unknown. Reason `stop_trail` (`trend_flip` once flipped). The broker sets `trail_active` on
   a `stop_trail` move, and on a `trend_flip` move that leaves the stop at or beyond the entry (6.10).
7. **Trend flip**: `trend_1h == -s` (unknown is not a flip), not flipped and `atr_trail` known ->
   `flag trend_flip`, candidate `bar.c - s * max(flip_tighten_atr * atr_trail, min_trail_r * r_dist)`,
   reason `trend_flip`. The flag goes out on the flip itself even when its candidate is not tighter
   than the current stop (that stop already protects at least as much); the flip waits while
   `atr_trail` is unknown, so the flag never goes out without its tightening. With `flip_tighten_atr`
   null the rule is off: no flag, no tightening, and a position flagged earlier trails at
   `trail_atr_mult` with reason `stop_trail` (the `swing` and `swing1h` books).

- A stop only moves in the trade's favour and stays strictly on the losing side of `bar.c`. At most one
  `move_stop` per call: the tightest valid candidate, with its reason; a tie goes to the earlier rule.
  Flags follow the move, in rule order. A close action ends the call (no other actions with it).
- Unknown is never zero: an ATR or swing price that is missing, not a number, not finite, too large for
  a float or not positive, a trend other than -1, 0 or +1, and an event time that is not a finite number
  are unknown, and a threshold or distance with an unknown input is not met yet. A bar with an unusable
  close, or a position without a usable entry or R distance, gets only the closes that need no price
  (the event flatten and the maximum hold); without a usable stop, no stop moves.
- `breakeven_stop` (a stop-out there nets 0 after both fees and stop slippage): long `E * (1 + taker) /
  ((1 - taker) * (1 - stop_slip))`, short `E * (1 - taker) / ((1 + taker) * (1 + stop_slip))`, with
  `stop_slip = stop_slippage_bps / 1e4 x slip_mult` (1 for the plain breakeven, `event_slip_mult` for
  the event protect). It assumes a taker entry, so a maker-filled entry nets a little above 0.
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
                                                # marks: symbol -> (price, time of that price)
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
              maker: bool = False, *, meta: dict | None = None) -> ClosedTrade
    def apply(self, symbol: str, actions: list[Action], ts: float) -> bool   # move_stop and flag only; True if changed
    def settle_funding(self, symbol: str, rate: float, interval_h: float, mark: float,
                       ts: float) -> tuple[float, ClosedTrade | None]   # (payment, liquidation if margin ran out)
```

- **Ownership**: only the broker changes a Position and only the broker writes it. It updates the water
  marks with every price it checks, before evaluating fills: `lo`/`hi` in `check_tick`, `bar.l`/`bar.h` in
  `check_bar`; live, the minute that contains the fill uses only ticks after the fill. So `mfe_r` and
  `mae_r` include the exit bar. `apply` handles `move_stop` (sets `stop` and `stop_reason`; a move that
  would loosen the stop, or is not strictly on the losing side of the last price, is refused; a move to
  the current stop does nothing) and `flag` (`stop_breakeven` sets `breakeven_done`, `trend_flip` sets
  `flipped`, `event_protect` sets `meta["event_protect"] = True` and leaves `breakeven_done` False), and
  saves the position in one transaction when anything changed. Close actions are not executed here: the
  Book queues them. Every action is checked before anything changes: ValueError for an unknown action
  kind, a stop move without a stop reason, or an unknown flag. A stop that moves is added to `stops`
  (below) from the later of `ts` and the last price's time, never before the history's newest row.
  `open_risk(symbol, side)` sums `risk.open_risk` over the matching open positions (inf when any of them
  is unusable).
- **Trail proven**: a `stop_trail` move sets `trail_active`, and so does a `trend_flip` move that leaves
  the stop at or beyond the entry (long: stop >= entry): that stop has proven the trade, as a trail
  there would, so the exit manager allows the longer hold and skips the laggard exit (6.9). A flip that
  only tightens a losing stop does not.
- **The last price** a stop move is judged against is the newest price the broker checked for the
  position: a closed bar's close (dated at the bar's end, and noted only once the bar ends after the
  open) or a tick range (dated at the tick), whichever is newer. For a tick range the adverse extreme
  counts (the low for a long), so a stop never lands where trades already printed. Late bars and marks
  do not count. With no price checked yet (right after `open` or `restore`) a stop move is refused.
- In one `apply` call, a refused stop move also drops the `stop_breakeven` and `event_protect` flags,
  which describe that move (the exit manager offers them again on the next bar); `trend_flip` still
  counts. Flags sent with no move apply as given.
- `open`: Reject `symbol_open` when the symbol is already open, Reject `margin` when `plan.margin + entry
  fee > free_margin()`. Fill = `plan.fill`, fee = `plan.notional * (maker_fee if plan.maker else
  taker_fee)`. Water marks start at the fill; `qty0 = qty`, `r_usd = plan.planned_loss`, `r_dist
  = |fill - stop|`, `partial_px`, `partial_pct` and `venue` as given; `score`, `kind` and `trigger_id`
  from the setup; `meta` gets `cost_usd`, `cost_r`, `cap`, `basis`, `level` and `target` from the plan
  and setup, plus `maker` (True only for a maker-filled plan) and `notional` (the entry notional), which
  the slippage stress needs (6.13). `liq_price` is computed again with `risk.liquidation_price` (leverage
  form), not copied from the plan. A plan or setup that cannot make a position at all (no usable side,
  symbol, time or positive prices, plan and setup for different trades, leverage below 1, the stop not on
  the losing side, no maintenance margin for the symbol, a partial target that is not a positive number
  or a share outside 0..1) is a ValueError, checked before the Rejects. `partial_px` is kept as given,
  even when the fill already passed it: the next check then takes the partial at that target with the
  maker fee.
- Every `ClosedTrade` copies `score`, `kind` and `trigger_id` from its position and carries `meta["r_usd"]`
  and `meta["cost_usd"]` for the **whole** position (not the piece's share), so stats can combine pieces;
  also `cost_r`, `cap`, `basis`, `maker` and `notional` when the position has them, `venue` when set, and
  `event_protect` when the position had an event protect. A piece adds `late_gap` or `funding_exhausted`
  where they apply, and the caller's keys from `close(meta=)`.
- `close(symbol, px, ts, reason, fraction=1.0, maker=False, *, meta=None)` closes `fraction` of the open
  qty at `px` with the taker fee (the maker fee for `maker=True`, a resting order); reason `partial` sets
  `partial_done`. ValueError when the symbol has no open position (the Book drops closes for positions
  already gone, so reaching here without one is a caller bug), for a price that is not positive, an
  unusable time, an unknown reason or `liquidation` (liquidations come only from the price checks), and a
  fraction outside (0, 1]. `meta` adds the caller's own keys to that piece's meta, saved with it (the
  engine marks a close it could not check with `{"gap_unreplayable": True}`, 6.21). They are cleaned like
  untrusted text: at most 16 keys of at most 32 plain characters, each holding true/false, None, a finite
  number or plain text cut to 200 characters (any other value is left out). A key the broker writes
  itself (`r_usd`, `cost_usd`, `cost_r`, `cap`, `basis`, `maker`, `notional`, `venue`, `event_protect`,
  `late_gap`, `funding_exhausted`, `pieces`) is dropped with a warning, never overwritten. A `meta` that
  is not a mapping is a ValueError. `close` does not move the water marks.
- **check_bar order** (worst case, deterministic):
  0. the position has no margin left (funding used it up; the payment and its liquidation are one write,
     so only a file written before that can hold such a position) -> liquidation at the bar's open,
     `meta["funding_exhausted"] = True`;
  1. the bar opens at or through the liquidation price -> liquidation;
  2. else it opens at or through the stop -> fill at `bar.o * (1 - s * stop_slip)`;
  3. else its range touches the stop (`bar.l <= stop` for a long, `bar.h >= stop` for a short) -> fill at
     `stop - s * max(stop_slip * stop, overshoot_frac * max(0, s * (stop - extreme)))`, where `extreme`
     is `bar.l` (long) or `bar.h` (short): a deep bar fills deeper;
  4. a stop fill at or through the liquidation price is a liquidation; so is a range that reaches the
     liquidation price without reaching the stop (only once funding has moved the liquidation price
     inside the stop);
  5. otherwise a partial fills only when the bar trades **through** the target (`bar.h > partial_px` for
     a long, `bar.l < partial_px` for a short), at the target with the maker fee; a bar that reaches both
     the stop and the target takes the stop. A partial that closes the whole remaining position
     (`partial_pct * qty0 >= qty`) is recorded with reason `take_profit`.
  `stop_slip` = `stop_slippage_bps / 1e4`, times `event_slip_mult` when `in_event`. A stop fill carries
  `pos.stop_reason`. A bar that cannot be trusted is ignored, late or not, with no store write: not
  `closed`, a price that is not a positive number, `l > min(o, c)`, `h < max(o, c)`, or a time off the
  minute.
- **Replays never act twice**: `check_bar` skips a bar with `bar.t <= pos.checked_t` and sets
  `checked_t = bar.t` after processing it (saved with the position), so a restart that replays minutes
  already processed changes nothing. It also skips a bar with `bar.t < opened_at` and leaves `checked_t`
  as it is: live, the minute that holds the fill is left to the ticks after it; in a backtest `opened_at
  == bar.t`, so the whole fill bar is checked.
- **Late bars** (`late=True`: a 1m bar that arrived after later minutes were processed, from a backfilled
  gap, 6.14): it ignores `checked_t` and does not change it; it checks the bar only when `bar.t` is at or
  after the minute the position opened (`opened_at // 60 * 60`), against the stop **in force when its
  minute began** (the newest `stops` row at or before `max(bar.t, opened_at)`; revision 2.5) and the
  current liquidation price, so a stop that trailed up after that minute never closes the position for a
  price it then allowed; a stop fill carries that row's `stop_reason`. When that stop cannot be known (the
  history no longer reaches back that far, or cannot be trusted, below) the bar fills nothing and a
  warning is logged. It takes no partial; it updates `low_water` only (a favourable extreme seen late
  never unlocks a breakeven or trail that was not given at the time); and any fill it causes carries
  `meta["late_gap"] = True`. It saves the position only when the worst water mark moved.
- **Stop history** (`Position.stops`, revision 2.5): `open` writes `[opened_at, stop, "stop_initial"]` and
  every stop move adds `[time, stop, stop_reason]` (above), saved with the position; only the newest 64
  rows are kept, so a late minute older than the oldest row kept is unknown. A position saved before the
  history existed has `[]`: an unmoved stop (`stop == initial_stop`, reason `stop_initial`) reads as the
  initial stop from the open, a moved one as unknown, and its next move starts a history from then. A row
  that cannot be read (not `[finite time, positive stop, a STOP_REASONS code]`) or is older than the row
  before it ends what can be trusted: only the rows after it count. A history whose newest row is not the
  current stop is not trusted at all.
- `check_tick(lo, hi)` uses the running low and high of the trades since the previous check (live checks
  every trade), the same rules with the touched price in place of the bar's extremes, and the same strict
  rule for partials: rules 0 (at the touched price), 3, 4 and 5; rules 1 and 2 need a bar's open.
  Ticks before `opened_at`, and ranges whose prices are not positive numbers or have `lo > hi`, are
  ignored. The water marks a tick moves stay in memory and are saved with the next write (after a restart
  the closed 1m bar, which covers the same ticks, moves them again). Live also runs `check_bar` on every
  closed 1m bar as an idempotent backstop: a closed position is gone and `partial_done` prevents a second
  partial.
- **Liquidation**: when `mark <= liq_price` for a long (live, `check_liquidation`) or per the bar rules
  above. Accounting: exit = the liquidation price, `gross = -margin` of the closed share (the whole
  isolated margin is lost), `fees = f * fees_paid` with **no** exit fee, funding as paid; reason
  `liquidation`. A position whose margin funding already used up (rule 0) is liquidated by the next price
  check at the price that check sees: the bar's open, the tick's adverse price, or the mark in
  `check_liquidation`, with `meta["funding_exhausted"] = True`.
- **Piece accounting** for a close of fraction `f` of the open qty: `gross = f*qty * s * (exit - entry)`;
  `fees = f * fees_paid + this exit fee`; `funding = f * funding_paid`; `net = gross - fees - funding`;
  `r_multiple = net / (r_usd * closed_qty / qty0)`; the position keeps `(1 - f)` of qty, margin,
  fees_paid and funding_paid; `realized += net`. `fees_paid` holds only the unallocated entry-fee share of
  the open qty; an exit fee goes only into its own piece. `Position.realized` is informational and never
  added to equity.
- **Funding**: `payment = qty * mark * rate * s` (positive = paid; longs pay positive funding). It is added
  to `funding_paid`, taken from the isolated `margin` (received funding adds to it), and `liq_price` is
  recomputed from the new margin. The settlement's `interval_h` is not used: the rate is already per
  interval. A settlement at T applies to a position if and only if `opened_at < T`, it is still open at
  T, and `T > pos.funding_ts`; applying it sets `funding_ts = T`, saved with the funding row in the same
  transaction, so a replayed settlement is never paid twice. Settlements are applied by timestamp even
  when the bar that contains T is missing.
- **Funding liquidation**: margin at or below zero after a payment is a liquidation at the **settlement
  mark** (the margin-form liquidation price is then beyond the mark), with `meta["funding_exhausted"] =
  True`. `gross = -margin` uses the margin the payment left, which is zero or less, so that piece's
  `gross` reads zero or more and its `margin` zero or less, while its `funding` holds the payments (this
  one included): `net` comes to exactly minus the posted margin and the fees. The payment, the closed
  piece and its fill reach the store in one call, `record_funding(..., pos, closed=(trade, fill))`
  (6.12), so they land together or not at all: a failed write leaves the position unpaid with
  `funding_ts` unchanged, and the settlement replays.
- `equity(marks, now, max_age_s)`: `starting_equity + realized + sum(open: unrealized(mark) - fees_paid -
  funding_paid)`. `marks` maps a symbol to `(price, time of that price)`; a mark that is missing,
  unusable or older than `max_age_s` (exactly `max_age_s` old is accepted) makes the result None, and
  that equity sample is skipped (reports print n/a). `free_margin() = starting_equity + realized -
  sum(open: margin + fees_paid + funding_paid)`, with the unallocated shares of the open positions:
  funding is paid out of the posted margin, so without its own term a payment would come back as free
  margin (and received funding, which sits in the margin, would count as spent).
- `realized`, `free_margin`, `equity`, `open_risk` and `day_net` use exact sums (`math.fsum` and exact
  partials), so they do not depend on the order pieces arrive in and a restored book matches an
  uninterrupted one bit for bit. Memory stays bounded: the newest 1000 finished positions for
  `recent_positions` (RiskGate asks for at most 1000) and the pieces closed in the 49 hours before the
  newest one for `day_net` (a local day is at most 25 hours long).
- `recent_positions(n)`: one combined `ClosedTrade` (piece 0) per finished position: gross, fees, funding
  and net summed over its pieces; `reason` = the final piece's; `r_multiple = net / r_usd`; `partial`
  False; `meta["pieces"] = k`. RiskGate, trade alerts and the desk use these rows.
- `restore()` rebuilds the book from the store after a restart: its open positions, `realized`, piece
  numbers, `day_net` and `recent_positions`. Nothing changes unless every read works. An open row that
  cannot be traded on (no id or symbol, an unknown side, a price, quantity or other number that is not
  usable, leverage below 1, a partial target or share out of range), two open positions for one symbol,
  or an unusable realized total raises StoreError: the desk stops rather than lose a position.
- **Ids**: position id `f"{variant}-{symbol}-{int(opened_at * 1000)}"`; `ClosedTrade.id` = the position id
  and `piece` = 1, 2, ... in order; fill id `f"{position_id}:{seq}"` with seq 0 for the entry. Fill dict
  keys: `id, ts, variant, symbol, side, kind (entry|partial|exit|liquidation), px, qty, fee, reason`.
  `side` is the position's side (long or short) on every fill, the entry and the exits alike; `kind` is
  `partial` for a piece and `exit` for the rest; `fee` is that fill's own fee (the entry fee on the
  entry fill, the exit fee on an exit, 0 on a liquidation); the entry fill's `reason` is the setup kind
  (or `entry`).
- Every state change is written to the store atomically (position row, fill row and trade row in one
  transaction) when a store is attached. A write that fails leaves the position as it was before the
  call and the error goes up; book-wide state (`realized`, `day_net`, the combined rows) changes only
  after the store accepts the write.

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
    def cancel_entries(self, now: float, code: str = "event",
                       reason: str = "event window opened: entry cancelled") -> list[Decision]
    def close(self, symbol: str, px: float, ts: float, reason: str, *, meta: dict | None = None,
              spread_frac: float | None = None) -> list[ClosedTrade]    # end_of_data, risk_off, manual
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
class FillResult:                                        # each field defaults to []
    decisions: list[Decision]; opened: list[Position]; closed: list[ClosedTrade]
def decide_all(books: Sequence[Book], setups: Sequence[Setup], snaps: Mapping[str, Snapshot],
               now: float, symbols: Sequence[str]) -> list[Decision]
class ShadowBook:
    def __init__(self, pcfg: dict, books: Sequence[Book], store: PerpsStore | None = None)
    def consider(self, setup: Setup, snap: Snapshot, now: float) -> None
    def fill_pending(self, symbol: str, px: float, ts: float, bar: Bar | None = None,
                     spread_frac: float | None = None, *, in_event: bool = False) -> list[ShadowOutcome]
    def on_bar_1m(self, symbol: str, bar: Bar, xin: ExitInputs, in_event: bool = False) -> list[ShadowOutcome]
    def on_late_bar(self, symbol: str, bar: Bar, ts: float) -> list[ShadowOutcome]
    def settle_funding(self, symbol: str, rate: float, interval_h: float, mark: float,
                       ts: float) -> list[ShadowOutcome]
```

The engine and the backtester drive books **only** through this module; neither calls a broker, gate or
exit manager directly (reading a book's state, such as `book.broker.positions` for a report, is fine).
Every position change they cause goes through a Book method: a fill (`fill_pending`), a price check
(`on_tick`, `on_mark`, `on_bar_1m`, `on_late_bar`), funding (`settle_funding`) or an immediate close
(`close`). Since revision 2.6 they call these methods through `timing.Sequencer` (6.11b), which owns the
order and timing of the calls.

- **Construction**: `Book(vcfg, pcfg, store)` builds its broker, its gate (`RiskGate(risk,
  pcfg["timezone"])`, which refuses an unknown time zone) and its exit manager. With a store it restores
  at once: `broker.restore()` (6.10) and the used trigger ids (below). The broker's restore is
  idempotent, so a caller that restores again changes nothing; without a store nothing is restored. An
  unknown `stop_basis` or `entry_mode` raises `ValueError`.
- `consider(setup, snap, now)`: a `now` that is not a finite number, and a snapshot that is None or for
  another symbol, raise `ValueError` (a caller bug: the verdict needs the setup's own snapshot). Then, in
  order, the first failure being the skip:
  1. an id already used (and not re-armed) -> skip `used`, with a sentence that says what this book did at
     the level and when, the time of that outcome in `pcfg["timezone"]`: "already queued an entry at this
     level at 13:50" (the entry still waits, or was waiting when the desk stopped), "already traded this
     level at 13:51" (the entry filled), "already skipped this level at 13:50 (score)" (the skip code), or
     "already decided this level" (an old row saved as the time alone, or a time that cannot be shown).
     This skip does not stamp the id again and leaves a waiting entry alone;
  2. `passes_variant` (inside an event window the setup carries the safety blocker `event`, so the Book
     never plans an entry there: it skips with `event`);
  3. the price: a `snap.price` that is not a positive number is a skip `price_unknown` "price unknown:
     no usable price to plan the entry from", before any stop is widened from it;
  4. **widen** the book's stop: `stop = risk.widen_stop(side, snap.price, setup.stops[basis], setup.atr,
     basis, book strategy, book risk, costs, snap.spread_frac)`; None (the stop or its floor is unknown)
     is a skip `stop` "the stop or its minimum distance is unknown, so no stop can be placed" and is never
     passed on as a stop;
  5. when the stop moved, the room is re-checked from it, **with its sign**: `room = s x (target - price)
     / |price - stop|` (minus infinity when the distance is 0); open sky (no target) passes; `room <
     min_rr` is a skip `room`: "no room left: the price is already at or past the target" when `room <=
     0`, else "only 1.6R of room to the target once the stop is widened to the floor" (floored to 0.1R).
     A price already past the target has negative room and fails, where the absolute value would read it
     as room;
  6. `plan_trade(setup, book risk, costs, mmr, max_leverage, basis=stop_basis,
     spread_frac=snap.spread_frac, price=snap.price, stop=stop)`, sized at the decision price
     (`in_event` False: 6.8); a symbol without a `maintenance_margin` or `max_leverage` entry is a skip
     `leverage` "no maintenance margin or leverage limit is set for BTC";
  7. `gate.allow(broker, setup, plan, now, pending=` the book's pending **entries** only`)`.

  A pass queues a `PendingOrder(kind="entry", venue=snap.venue, created_at=now, expires_at=now + ttl,
  ...)` and returns None; a failure returns the skip `Decision` with the Reject's code and sentence. **The
  trigger id**: a skip for a safety code (`SAFETY_BLOCKERS`, `price_unknown` and `event` included) does
  not use the id: nothing was decided on the setup's merits, so the level stays free for when the blocker
  clears; for the same reason a `cancel_entries` with a safety code frees the id of each entry it cancels
  (below). Every other outcome uses the id up (an entry queued; a filter, kind, stop, room, leverage, plan
  or gate refusal) and saves it, so a restart keeps it. A setup without a trigger id is never kept as
  used.
- **Entry modes**: `market`: the order fills at the next price and waits at most 60 s. `retest`
  (breakout and donchian kinds only; other kinds enter at market): a limit at the broken level `L`, valid
  `retest_minutes`; when the setup has no level, or the last price is already through `L` at the
  decision, the order is a market entry.
- `decide_all(books, setups, snaps, now, symbols)`: per book, sort the boundary's setups by (score
  descending, `room_r` for the book's basis descending, index in `symbols`, long before short, kind
  order breakout > pullback > reclaim > donchian, then the symbol and the trigger id) and call `consider`
  in that order, so the best setups get the slots and pending entries count against the limits. A book left out
  of `open_books` (`Book.opens` False) is passed over: no entry, no re-entry, no journal row. A score
  that is not a finite number, or a `room_r` that is None or NaN, sorts last (as minus infinity); open sky
  (`room_r` = `inf`) sorts first. The order never depends on which symbol's data arrived first. A setup
  whose symbol has no snapshot in `snaps` is journaled with `note_skip(symbol, now, "price_unknown",
  "price unknown: no snapshot for this coin at the decision", setup)` (its id stays unused).
- `fill_pending` (live: each trade on that symbol while an order is pending, `px` = its price; backtest:
  the next 1m open, `px = bar.o`, with `bar`):
  - a `px` that is not a positive number, a `ts` that is not finite, or a `ts` before the order's
    `created_at` never fills it (a price from before the decision);
  - an entry with `expires_at <= ts` is never filled (`expire_pending` journals it);
  - a **market** entry: the stop is widened to the book's floor measured from `px` (`widen_stop` with
    `setup.atr` and `spread_frac`), re-planned with `plan_trade(..., price=px, stop=widened)`, and its
    room re-checked from the fill with the sign, `s x (target - fill) / |fill - stop| >= min_rr` (open
    sky passes); a failure, a `widen_stop` of None included, is a skip `moved` "price moved away". The
    re-plan never passes `in_event=True`, even when the fill falls inside a window that opened after the
    decision (6.8);
  - a **retest** limit fills only when a later trade or bar trades **through** it (long: the low of a
    trusted `bar` below the limit, else the trade price below it), at the limit (at `bar.o` when the bar
    opened through it), with the maker fee and no slippage. Its stop is the wider of `setup.stops[basis]`
    and the retest low `- 0.25 x setup.atr` (long; mirror for short; the retest low is the lowest price
    seen since the order was queued, the filling trade included, and the fill bar's low when a bar is
    passed), then widened to the floor from the fill and re-planned with `maker_entry=True`; the same
    room check and the same rules (no `in_event`, a `widen_stop` of None is a failure). Without
    `setup.atr` or the basis stop the retest stop cannot be placed. A failure is `moved`;
  - **at the fill the gate runs again**: the re-made plan goes through `gate.allow` at the fill time,
    against the book's other waiting entries, so a loss, a cooldown or a new position since the decision
    can still stop it (the gate's own code and sentence); a fill the broker refuses (`margin`) is
    journaled with the broker's code and sentence. An entry that does not open keeps its id used, and its
    saved row then names that skip code;
  - **a fill that raises** (revision 2.5): the order leaves `pending` before the gate and the broker run;
    if either raises an `Exception` (not a cancellation), the entry is journaled as skip `shutdown` "the
    fill raised an error before the order opened (RuntimeError: ...)" (the error's type and the first 200
    characters of its text), its id stays used with the row naming `shutdown`, and the error goes on to
    the caller, so an order is never lost without a Decision. A store write that fails after the broker
    opened the position (the trigger row or the journal) is not caught: the position is open and saved,
    its `enter` Decision may be missing, and the error goes on;
  - a **close** fills at `px` moved against the position by `entry_slippage_bps` (times
    `event_slip_mult` when `in_event`) plus half the spread when known (not scaled), with the taker fee.
    A close for a symbol whose position is already gone is dropped without a fill or a Decision; while a
    close is pending for a position, a second close for it is ignored (the first one stands).
- **The Book records** every final Decision in its store (when one is attached) and returns it; callers
  never record decisions themselves. Likewise it records shadow outcomes (ShadowBook) and trigger ids.
- `in_event` (stop slippage x `event_slip_mult`) is True while the event state's `blackout` is True
  **and** its source is `forexfactory` or `file`; fixed windows never set it (6.5). The engine and the
  backtester compute it once per minute from the same event state as `exit_inputs`. Entries never use it
  (no entry is planned or re-planned for an event window, 6.8): in `Book.fill_pending` and
  `ShadowBook.fill_pending` it scales only a waiting close's slippage (and the shadow's close at the next
  bar's open in `ShadowBook.on_bar_1m`).
- Exactly one `Decision` per book per setup is written, when its outcome is final: `enter` (with `plan`)
  or `skip` (with the deciding code and sentence).
- `expire_pending(now)`: an entry with `expires_at <= now` -> skip `expired`: a market entry unfilled
  after 60 s "no trade within 60 s", a retest limit unfilled after `retest_minutes` "no retest within 30
  min" (counted as a missed trade). The engine calls it every second (6.21), the backtester at step 1b of
  every minute and before each decision batch (6.18). Pending orders live in memory only: `drop_pending`
  on a clean shutdown journals each entry as skip `shutdown` ("the desk stopped before the order filled")
  and drops waiting closes quietly (the position stays open and saved, and the exit manager asks again on
  the next bar); its code must be a `SKIP_CODES` code (`ValueError`). A crash loses them; their ids stay
  used, and the saved row still reads `queued` ("already queued an entry at this level at ..." until the
  id re-arms or its TTL runs out).
- `cancel_entries(now, code="event", reason="event window opened: entry cancelled")`: journals every
  waiting entry, in order, as a final skip with that code and sentence and drops it; waiting closes stay.
  A safety code (`SAFETY_BLOCKERS`, the default `event` included; revision 2.5) frees the entry's id, as a
  safety skip at the decision does: nothing was decided on the setup's merits, so the level can trade once
  the window is over. Any other code keeps the id used, and its row names the code. Only the row the
  cancelled order wrote is freed or renamed, never one a later decision replaced. A `now` that is not
  finite or a code outside `SKIP_CODES` raises `ValueError`. The engine and the backtester call it each
  minute while the event state's `blackout` is True, whatever its source (6.18, 6.21), so an entry queued
  before a window opened never fills inside it.
- `close(symbol, px, ts, reason, *, meta=None, spread_frac=None)`: closes the symbol's whole position now,
  for `end_of_data` (6.18), `risk_off` (a gap that cannot be replayed passes `meta={"gap_unreplayable":
  True}`, 6.14, 6.21) or `manual`; any other reason raises `ValueError` (the exits queue the others). The
  fill follows a waiting close's rule: `px` moved against the position by `entry_slippage_bps` plus half
  the spread when known (never event-scaled), the taker fee, through `broker.close(symbol, fill, ts,
  reason, 1.0, meta=meta)`. A close still waiting for the symbol is dropped once this one is booked. No
  position: `[]` and nothing is written (a waiting close for the gone position is forgotten; the price is
  not needed then). A `ts` that is not finite raises `ValueError` whether or not a position is open; with
  a position, so do a `px` that is not a positive number and a `meta` that is not a mapping (the broker
  refuses it, 6.10), and a `ts` before the position opened (revision 2.5), and the position and any
  waiting close stay as they were.
- `note_skip`: journals a final skip Decision for something the caller decided not to evaluate (the
  `replayed` decisions after downtime or too late, 6.18, 6.21); side, kind, score and trigger id come
  from `setup` when given. It does not use up the trigger id. A code outside `SKIP_CODES` raises
  `ValueError`.
- `on_tick` and `on_mark`: `broker.check_tick(symbol, lo, hi, ts, in_event)` and
  `broker.check_liquidation(symbol, mark, ts)`.
- `on_bar_1m`: a bar that is not closed, not on a whole minute, or that the broker cannot trust (6.10)
  changes nothing: no check, no exits, no post-exit sample, so a time exit waits for the next trusted
  bar. Otherwise, for an open position and a bar newer than its `checked_t`: `broker.check_bar` ->
  `exits.on_bar_close(now = bar.t + 60)`, only for a bar that ends after the position opened ->
  `broker.apply` for stop moves and flags at once -> close actions queued as `PendingOrder(kind="close")`
  for the next price.
- **Post-exit excursion**: stop-outs (`STOP_REASONS`) from `on_tick`, `on_bar_1m` and `on_late_bar` are
  followed for `post_exit_h` (4 h): over the trusted 1m bars that open at or after the exit and end
  within `post_exit_h` of it, the best favourable move from the **exit price**, `max(0, s x (extreme -
  exit)) / r_dist`, is written as `meta.post_exit_mfe_r` on the first such bar and on every improvement,
  to the store (`update_trade_meta`) and to the ClosedTrade returned earlier (so a backtest sees it too).
  At most 200 stop-outs are followed per book (the oldest is dropped). Reports only.
- `on_late_bar`: `broker.check_bar(symbol, bar, ts, late=True)` (6.10) for a bar that arrived late,
  checked against the stop in force when its minute began; no exit evaluation, no partials.
- **Partials**: with `exits.partial_at` set, `open` gets `partial_px` = the setup's target (`"level"`;
  with open sky, `fill + s * partial_fallback_r * r_dist`) or `fill + s * partial_at * r_dist` (a number
  of R), and `partial_pct`.
- **Used trigger ids** are kept per book with the time of their use, its outcome and the time of that
  outcome, saved in kv `trigger_ids:<book>` as `{id: {"ts": time used, "outcome": "queued", "enter" or a
  skip code, "at": outcome time}}` (6.12). A row saved by an older version as the time alone loads with an
  unknown outcome, an outcome that is none of `queued`, `enter` or a skip code reads as unknown, a missing
  or unreadable `at` (or one before `ts`) reads as `ts`, a row that cannot be read is ignored, and a value
  that is not a mapping logs a warning and loads as none. An id is used until `trigger_ttl_h` after its
  use, or until `rearm` frees it once a 15m bar closes back past the id's level by `0.5 x ATR(15m)` (long
  id: `close < level - 0.5 x ATR`; short: `close > level + 0.5 x ATR`; the engine and the backtester call
  `rearm` for every book on each closed 15m bar). Ids are pruned after 48 h, or after `trigger_ttl_h` when
  that is longer, so pruning never re-arms an id early. A row stamped more than 300 s after now is
  corrupt: it never counts and is pruned by the next decision, use or rearm. An id that is not
  `symbol:side:kind:level` only re-arms by time. The outcome is `queued` from the moment the entry is
  queued (revision 2.5), `enter` once it fills, and the skip code when it ends without a fill (moved, a
  gate or broker refusal, expired, a cancel with a code that is not a safety code, dropped, a fill that
  raised), with `at` the time of that outcome (`ts` stays the decision's: the TTL and pruning count from
  it), but only while the row is still the one this order wrote. So while an entry waits (a retest limit
  up to `retest_minutes`), a new trigger at the level reads "already queued an entry at this level at
  13:50", and once it fills "already traded this level at 13:51".
- `ShadowBook`: every setup with a positive stop for the base book's default basis (blocked or not, every
  kind) becomes a shadow trade, **one per trigger id** (an id shadowed within the last `trigger_ttl_h`
  is not shadowed again; after that it is, even while its first shadow is still open): base exits, no
  gate and no daily or portfolio limits, checked on closed 1m bars only (never ticks), live and in a
  backtest alike, through one store-less `PerpsPaperBroker` per open shadow trade, each starting with
  $10,000 so margin never refuses it. A snapshot that is None or for another symbol raises
  `ValueError`, as in `Book.consider`.
  - **Fills**: a shadow waits for the next price like a market entry and lapses 60 s after the decision.
    `fill_pending(symbol, px, ts, ..., in_event=False)` (live: each trade, called with the books' and the
    same `in_event`, 6.21) fills the waiting shadows decided at or before `ts`; when no trade was passed,
    the first trusted 1m bar that opens within those 60 s fills it at its open (`on_bar_1m`, the
    backtest's rule). A close that the base exits asked for fills likewise at the next price passed, else
    at the next bar's open, at that price moved against the position by entry slippage (times
    `event_slip_mult` with `in_event`, as a Book's waiting close; revision 2.5) plus half the spread when
    known (not scaled). Shadow entries ignore `in_event`.
  - **Plan**: leverage 1, margin = notional = $1,000, fill = the next price plus entry slippage (plus half
    the spread when known), taker fee, stop = the default-basis stop widened to the base floor measured
    from the fill, `planned_loss` as in `plan_trade` step 4. A shadow is never refused for costs, bands
    or the loss cap. Three cases differ: without a known floor it keeps the setup's stop unwidened; a
    shadow whose stop is not on the losing side of its fill is dropped; and a symbol without a usable
    maintenance margin (`0 < mmr < 1`) is not shadowed. A dropped shadow is logged and never recorded.
  - Funding is settled (`settle_funding`), event slippage applies (`on_bar_1m(in_event)`), late bars are
    checked (`on_late_bar`). A bar the broker cannot trust fills nothing and runs no exits.
  - On close it records a `ShadowOutcome`: net R, exit reason, mfe/mae, the setup's blocker codes, score,
    components, features, and each book's **verdict**: the code that book's `consider` would skip with
    **before the gate**, from the same steps (`passes_variant`, the price, the widened stop, the signed
    room from a widened stop, `plan_trade` with its leverage check, at the decision price), else `""`.
    Portfolio limits are not part of the verdict. `features["books"]` = `{book: {"cost_r", "leverage",
    "cap", "stop_pct"}}` for **every book for which `plan_trade` gives a Plan** with its widened stop,
    whatever its verdict (a book whose filter or the event blocker refused the setup is listed when its
    plan exists), where `stop_pct` is that plan's stop distance as a fraction of its fill (`|fill - stop|
    / fill`). So the shadow run records the base book's real (widened) stop distance in
    `features["books"]["base"]["stop_pct"]`, which the stats cost table reads first (6.13); measured from
    the fill, it lines up with the 0.6 / 1.35 / 2.85% leverage bands (6.8).
  - Every call that finishes shadow trades (`fill_pending`, `on_bar_1m`, `on_late_bar`,
    `settle_funding`) records their outcomes at once and returns them as `list[ShadowOutcome]`; nothing
    is held back for a later call, and a `fill_pending` with an unusable price or time fills nothing and
    returns `[]`. At most 500 shadows wait for a fill and 500 are open at once; past that the oldest is
    dropped with a warning, unrecorded. Open shadow trades at shutdown are dropped, never recorded (an
    unfinished trade has no outcome).

### 6.11b timing.py — the shared timing of the engine and the backtester

```python
def decision_boundary(minute: int, tf: str) -> int | None    # minute + 60 when it ends a decision bar
def is_boundary(now: float, tf: str) -> bool
def next_boundary(t: float, tf: str) -> int                    # the first boundary strictly after t
def is_fresh(boundary: float, now: float, max_delay_s: float) -> bool   # now - boundary <= max_delay_s
def on_the_hour(ts: float) -> float                            # within 60 s of an hour: that hour
def is_blackout(state) -> bool                                 # blackout on, or the state missing (6.6)
def is_real_event(state) -> bool                               # in_event: a real calendar's blackout
REPLAYED = "decision bar too old: no entries"
@dataclass
class Batch:                                                   # one decision batch, all as of `now`
    now: int; at: float; symbols: list[str]; late: bool
    inputs: dict[str, dict]; snaps: dict[str, Snapshot]; setups: list[Setup]; decisions: list[Decision]
@dataclass
class Report:                                                  # what one call did, in order
    entries: list[tuple[str, str, str, object]]                # (book or "shadow", symbol, kind, object)
    batches: list[Batch]; skipped: list[tuple[int, str]]       # (boundary, symbol) journaled replayed
    bars: list[tuple[str, dict[str, list[Bar]]]]               # what each BarStore call closed
    checked: list[tuple[str, int]]                             # 1m bars every book and the shadow processed
class Sequencer:
    def __init__(self, pcfg: dict, books: Sequence[Book], shadow: ShadowBook | None, bars: BarStore,
                 baselines: Mapping[str, VolumeBaseline], state: InputState, strategy: Strategy,
                 events: Callable[[float], dict | None], *, mode: str = "backtest",
                 since: float | None = None, sink: Callable[[tuple], None] | None = None)
    # both paths
    def funding(self, symbol: str, ts: float, rate: float, interval_h: float, mark: float) -> None
    def note_book(self, book: BookSnapshot) -> None
    def begin_replay(self, last_bar: Mapping[str, int | None]) -> None
    def end_replay(self, until: float) -> Report
    def bar_1m(self, symbol: str, bar: Bar, *, now: float | None = None) -> Report
    def empty(self, symbol: str, start: int, end: int, *, now: float | None = None) -> Report
    def risk_off(self, symbol: str, px: float, ts: float, *, opened_before: float | None = None,
                 now: float | None = None) -> Report
    def finish(self, last: Mapping[str, tuple[float, float]]) -> Report
    # the backtester
    def begin_minute(self, minute: int) -> Report
    def close_minute(self, minute: int) -> Report
    # the engine
    def trade(self, symbol: str, trade: Trade, recv_ts: float, *, now: float | None = None,
              spread_frac: float | None = None) -> Report
    def mark(self, symbol: str, mark: float, ts: float, *, now: float | None = None) -> Report
    def tick(self, now: float, *, flush: Iterable[str] = ()) -> Report
    def shutdown(self, now: float) -> Report
    # views
    def pending_boundary(self) -> int | None; def deferred(self) -> int
    def inputs_as_of(self, now: float) -> InputState; def event_state(self, t: float) -> dict | None
```

The engine (6.21) and the backtester (6.18) drive books, the shadow run, the BarStore's book-facing
results and the decisions **only** through a Sequencer; it in turn drives books only through 6.11's
methods. It is plain synchronous code: time is what the caller passes in (no clock is read), there is no
network and no asyncio, and it stores nothing of its own. `events(t)` returns the event state at t (live:
`EventCalendar.state(t, news.upcoming(t))`, None passed on unchanged; a backtest:
`EventCalendar.state(t, None)`); the answer for each t is kept (the last 256), so one minute reads one
state. `mode` is `"live"` or `"backtest"` (ValueError otherwise); a `decision_tf` other than 1m, 5m or 15m
is a ValueError. `sink`, when given, sees each Report entry the moment it happens (the alerts; a journal
that must copy a position before a later step of the same call checks it). Report entries are the books'
own objects: a stop-out's `post_exit_mfe_r` is written into its ClosedTrade later (6.11).

- **Boundaries.** A decision bar of `decision_tf` (fixed lengths, epoch-aligned, so a local DST change
  never moves one) closes when its last minute closes; minute T completes a boundary when `T + 60` is a
  multiple of its length, and the decision is made as of that boundary, `now = tf_end(B)`. A decision is
  fresh while the driver's clock is at most `min(decision_max_delay_s, decision bar)` past its boundary,
  so a boundary is settled before the next begins. Boundaries at or before `since` (or the first time seen)
  are never decided.
- **The minute turn** of minute T runs before any price of minute T reaches a book: the settlements due by
  T (`funding()` places a row within 60 s of an hour on that hour, rounds any other to the whole second,
  and takes one settlement once; each is paid to every book and the shadow run in time order, then becomes
  `InputState.settled[symbol]`), every book's `expire_pending(T)`, and, while `is_blackout(events(T))`,
  every book's `cancel_entries(T)`. Turns run for every minute in order (`begin_minute`, a venue bar, or
  live a trade or mark of the minute and each tick for minutes that began at least `grace_s` ago), so an
  expiry or a cancel is stamped with its own minute in both paths. A settlement handed over after its
  minute's turn ran is paid in the next turn (logged).
- **A price** at ts (a live trade; the open of a venue bar): every book's `fill_pending(symbol, px, ts,
  bar=..., spread_frac=..., in_event=...)`, then the ShadowBook's with the same `in_event`, which is
  `is_real_event(events(minute start))`; a live trade then goes to every book's `on_tick(symbol, px, px,
  ts, in_event)` with the state at the minute's **end**, the state that minute's bar check uses, so a stop a
  tick fills pays the slippage the backtest's bar check would. A venue bar fills at its open only when no
  trade of that minute reached the books.
- **A closed bar.** `trade` (BarStore.on_trade with the hub's receive time), `bar_1m` (on_bar_1m),
  `empty` (clear_gap) and `tick` (flush, for the symbols named) feed the BarStore first; then each 5m bar
  closed adds its `rolling_volume` sample to the baseline, each 15m bar runs every book's `rearm(symbol,
  close, ATR(15m), tf_end)`, each 1m bar goes through `exit_inputs(bars, symbol, events(t + 60),
  pcfg=pcfg)` and every book's `on_bar_1m`, then the shadow's, with `in_event` from that state, and is
  listed in `Report.checked` (the engine's `perps_last_bar`). A 1m bar at or before the symbol's last
  closed minute is **late**: every book's `on_late_bar(symbol, bar, now)` and the shadow's, nothing else.
  In backtest mode `bar_1m` also sets the trade time to the bar's end (6.6 rule 7).
- **Decisions.** The boundary batch decides every symbol whose decision bar a bar closed: first the turn of
  every earlier minute and every book's `expire_pending(now)`, then `inputs_as_of(now)` ->
  `snapshot_inputs` -> `build_snapshot` -> `Strategy.evaluate` per symbol (in the order their bars closed),
  `decide_all(books, setups, snaps, now, pcfg["symbols"])` and `ShadowBook.consider`. A symbol whose
  decision bar a clear closed is decided right after it in a batch of its own, as of the same boundary, and
  so is a symbol whose bar closes later while fresh (each `Batch.late`). A symbol not decided while fresh
  is journaled by every book with `note_skip(symbol, now, "replayed", REPLAYED)` (`Report.skipped`) and is
  never decided later. Backtest: `close_minute(T)` runs all of this at once when `T + 60` is a boundary,
  journaling at once every symbol whose bar has not closed. Live: the boundary batch runs once every
  symbol's bar has closed, or at `tick(now >= B + grace_s)` after its flush; a clear or a bar that closes a
  waiting symbol decides it in the same call while fresh; any call whose clock (`now`) is past the
  freshness settles the boundary first, journaling the rest.
- **Book state as of the boundary** (6.21 requirement 14, 6.18 requirement 2): every book event at or
  after the boundary not yet settled (a fill or tick at `ts >= B`, a mark, a late bar handled at or after
  B, the turn of minute B and later, the rearm and exits of a bar that ends after B) waits in an ordered
  queue, with the inputs it needs read when it came (`exit_inputs` from the store as it stood); work for a
  bar that ends by B runs at once. When B is settled (every symbol decided or journaled) the queue runs in
  the order it came, with the prices and times it carried: on paper a fill's result depends only on its
  price and time, so only the moment it is reported moves (at most the freshness window). A late batch
  therefore sees what the boundary batch saw plus the bars that ended by B, and the gate still runs again at
  the fill (6.11). In a backtest the queue stays empty: each minute is closed before the next is fed. The
  queue holds at most 50,000 events; past that the boundary is settled at once, its waiting symbols
  journaled `replayed`.
- **Inputs as of the boundary** (6.21 requirement 15): `inputs_as_of(now)` is a copy of the InputState with
  the last trade time at or before now (kept per minute for the last 16 minutes with trades; inside a
  minute the first trade is the lower bound), the ctx samples stamped at or before now, the newest order
  book stamped at or before now (`note_book` keeps the last 64 per symbol), the liquidation sources
  connected by now and `events(now)`; the liquidation totals already count only whole buckets that ended by
  now (6.6 rule 4). So the 300 s look-ahead features.py allows for skew never reaches a decision.
- **Restart replay** (6.21 Start) and the backtest's warm-up: between `begin_replay(last_bar)` and
  `end_replay(until)` the BarStore and baselines take every bar, the books and the shadow act (turns,
  fills at replayed opens, funding, rearm, exits) only for bars after `last_bar[symbol]` (None: every bar),
  and nothing is decided or journaled; every boundary at or before `until` counts as replayed, and the next
  is the first decided.
- **The end.** `risk_off` closes each book's position on the symbol (opened before `opened_before`) at the
  worse of its stop and `px` with `Book.close(..., "risk_off", meta={"gap_unreplayable": True})`, the
  lost gap of 6.14 and the unreplayable restart of 6.21; `finish` settles any open boundary, runs the queue
  and closes every position with `Book.close(symbol, last close, its time, "end_of_data")` (open shadow
  trades are dropped); `shutdown` does the same settling and then every book's `drop_pending(now)`.

**How the backtester drives it** (6.18): build the books, the shadow run, the BarStore, the baselines, the
InputState and the Strategy; seed; `begin_replay({symbol: start - 60})`, `bar_1m` (or `empty` for a
minute a complete file lacks) for every minute of `[U, start)`, `end_replay(start)`; hand over every
settlement with `funding(...)` (mark = the previous close) before its minute; then for each minute T:
`begin_minute(T)`, each symbol's `bar_1m(symbol, bar)` or `empty(symbol, T, T + 60)`, the ctx sample when
`T + 60` is a boundary (6.6 rule 6), `close_minute(T)`; at the end `finish(last closes)`. Collect every
Report.

**How the engine drives it** (6.21): `mode="live"`; at start `begin_replay(perps_last_bar)`, `bar_1m(...,
now=clock())` for the replayed bars (funding through `funding()`), `end_replay(clock())` (or `risk_off` for
what cannot be replayed); then the FeedSink: `on_trade` -> `trade(symbol, trade, recv_ts, now=clock(),
spread_frac=latest book)`; `on_bars` 1m -> `bar_1m(symbol, bar, now=clock())` for each bar (late ones
included); `on_empty` -> `empty(symbol, start, end, now=clock())`; `on_gap_lost` -> `risk_off(symbol,
next price, clock(), opened_before=end)`; `on_book` -> `note_book`; a mark from the ctx poll ->
`mark(...)`; each settlement -> `funding(...)` before its hour begins; `step()` every second ->
`tick(clock(), flush=symbols whose trade stream is up)`; shutdown -> `shutdown(clock())`; a venue switch
-> a new Sequencer on the new BarStore, baselines and InputState with the same books. The engine still
copies `hub.liq_sources()` into `InputState.liq_since` and appends the ctx samples; it saves
`Report.bars`, moves `perps_last_bar` from `Report.checked` and feeds the alerts and health from
`Report.entries`.

### 6.12 store.py — data/perps.sqlite

```python
from ctmc.perps.models import StoreError   # re-exported: the file is not a store this code may use
class PerpsStore:
    def __init__(self, path: str | Path = ":memory:", readonly: bool = False)
    def open_position(self, pos: Position, fill: dict) -> None
    def update_position(self, pos: Position) -> None
    def close_position(self, trade: ClosedTrade, fill: dict, remaining: Position | None = None) -> None
    def positions(self, variant: str | None = None) -> list[Position]
    def trades(self, variant=None, since=None, until=None) -> list[ClosedTrade]      # pieces
    def update_trade_meta(self, trade_id: str, piece: int, meta: dict) -> None
    def realized(self, variant: str) -> float
    def record_funding(self, ts, variant, position_id, symbol, rate, payment, pos: Position, *,
                       closed: tuple[ClosedTrade, dict] | None = None) -> None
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
  user_version = 2`; a file at version 2 whose tables have exactly the columns listed below opens as it
  is; any other file (another version, foreign tables, a `data/perps.sqlite` left by an earlier tester,
  a version-2 file whose columns differ: "says perps schema version 2 but its tables do not match")
  raises `StoreError` naming the path and is never altered. There is no migration. The engine stops with
  that message instead of trading on a store it does not understand. Empty means zero bytes, or a SQLite
  file with no schema version, no application id and nothing at all in it, not even SQLite's own
  statistics tables. Writer connections use `isolation_level=None` with explicit `BEGIN IMMEDIATE ...
  COMMIT` per state change (ROLLBACK on any error), never held across an `await`, and `busy_timeout`
  250 ms. Readonly opens use `Path.resolve().as_uri() + "?mode=ro"`, timeout <= 3 s, never create the
  file and never run writing pragmas. The backtester never opens `data/perps.sqlite` for writing.
- **The file is checked before anything can change it.** A link is followed first (SQLite opens the
  file it points at and keeps the log beside that file). A file that is not empty but does not start
  with SQLite's 16-byte header is refused before any connection (SQLite reads a one-byte file as an
  empty database and would write a schema over it). With no `-wal` beside the file, it is read with
  `?mode=ro&immutable=1`, which takes no lock and creates or deletes nothing; with a `-wal`, through a
  plain read-only connection that reads the log too. A `-wal` beside a missing or empty file is refused
  (SQLite would delete it on the first open: it may hold the last commits of a moved database), and
  nothing is changed. Nothing that writes (the schema, the WAL switch) runs before the check passes, and
  a new file's emptiness is checked again under the write lock, so two starts racing on a new file
  cannot both create it.
- **Read-only refusals**: a read-only `':memory:'` store raises `StoreError` (it would always be empty);
  so does a missing file (nothing is created; the engine creates it on its first start), an empty file
  ("the engine has not created the perps store yet") and a folder or device. Any write on a read-only
  store raises `StoreError`.
- Positions are stored as JSON of the dataclass; unknown keys are ignored and missing keys take the
  dataclass default (then `__post_init__` fills `qty0` and the water marks). Setups inside decisions and
  shadow rows are stored as JSON digests, not objects.
- Tables (these exact columns; every table is a rowid table, so `prune` deletes in batches by rowid):
  `positions(id PK, variant, symbol, data, updated_at)`; `trades(id, piece, variant, symbol, side,
  opened_at, closed_at, net, reason, data, PK(id, piece))`; `fills(id PK, position_id, ts, variant,
  symbol, side, kind, px, qty, fee, reason, data)`; `decisions(ts, variant, symbol, action, code,
  trigger_id, data)`; `shadow(ts, trigger_id, symbol, closed_at, data)`; `equity(ts, variant, equity,
  realized, unrealized, open_positions)`; `funding(ts, variant, position_id, symbol, rate, payment)`;
  `settlements(symbol, ts, rate, interval_h, source, estimated, PK(symbol, ts))` (a settled rate replaces
  an estimate for the same time, an estimate never replaces a settled rate); `ctx(symbol, minute, ts,
  source, mark, index_px, mid, funding_rate, funding_interval_h, open_interest, day_volume_usd,
  PK(symbol, minute))` (`MarketCtx.index` is stored as `index_px`; one sample per symbol per UTC minute,
  and an older sample never replaces a newer one); `bars(symbol, tf, t, src, o, h, l, c, v, buy_v, n,
  PK(symbol, tf, t))` (a save replaces the row); `feed_status(source, kind, symbol, ok, last_ts, detail,
  PK(source, kind, symbol))` (a per-symbol feed keeps one row per symbol, a whole-source row has symbol
  `""`); `kv(key PK, value)`.
- `close_position(trade, fill, remaining=None)` writes the trade row, its fill and the position's new
  state in one transaction: without `remaining`, or with no qty left in it, the position row is deleted;
  a `remaining` with another id is a ValueError. `record_funding(..., pos)` saves the payment and the
  position (with its new `funding_ts`) in one transaction. With `closed=(trade, fill)`, the liquidation
  that payment caused (6.10), the same transaction writes the payment, the closed piece and its fill and
  deletes the position, so the payment and the liquidation land together or not at all.
  `trades(since, until)` returns pieces with `since <= closed_at < until`; `update_trade_meta` merges keys
  into a stored piece's meta (a piece that is not stored is left alone).
- Indexes: `trades(variant, closed_at)`, `decisions(ts)`, `decisions(variant, ts)`, `equity(variant, ts)`,
  `fills(position_id)`, `funding(position_id)`, `shadow(ts)`.
- Retention (`prune`, in batches with the caller yielding between batches, then
  `wal_checkpoint(PASSIVE)`), from `pcfg["retention_days"]`: decisions 90 days, 1m bars and ctx samples
  120 days (enough for a parity replay), other bars, fills, equity, funding, settlements and shadow 400
  days. Positions, trades, **1d bars**, `feed_status` and `kv` are never pruned (the weekly and monthly
  trends are built from up to 800 daily bars). A row expires when it is strictly older than its kind's
  retention, in 86400-second UTC days; a retention value that is not a number of at least 1 day keeps
  that kind of row (with a warning): deleting nothing is the safe way to fail.
- The engine keeps `kv perps_last_bar` = `{symbol: t of the last 1m bar every book processed}`, written
  in its own transaction after every book (and the shadow) has processed that bar. A crash between the
  books' writes and this one replays the bar on restart, and the replay changes nothing: `checked_t`
  and `funding_ts` (6.10) make each book skip what it already did.
- Each book keeps its used trigger ids in `kv trigger_ids:<book>` = `{trigger_id: {"ts": time of use,
  "outcome": "queued", "enter" or a skip code, "at": time of that outcome}}`, rewritten whole on every
  change (6.11). A row an older version saved as the time alone (`{trigger_id: time}`) still loads, with
  an unknown outcome, and a row without `at` (revision 2.4) reads `at` as `ts`.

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
def equity_at(ts: float, equity_series: Sequence[tuple[float, float]] | None, trades: Sequence[ClosedTrade],
              starting_equity: float, added: Sequence[tuple[float, float]] = ()) -> tuple[float, float]
def by_day(trades: Sequence[ClosedTrade], tz: str, equity_series: Sequence[tuple[float, float]] | None = None,
           added: Sequence[tuple[float, float]] = (), start: tuple[float, float] | None = None) -> list[dict]
def slippage_stress(trades: Sequence[ClosedTrade], costs: dict,
                    mults: Sequence[float] = (1.5, 2.0)) -> dict[float, float]   # mult -> net
EXIT_BOOKS = frozenset({"stop5m", "retest", "no_be", "quick", "ride", "scale", "flat_events"})
```

- `by_day`: one row per local day (midnight to midnight in `tz`) on which a position closed or the equity was
  sampled, oldest first: `day` (a date), `closed`, `wins` and `net` (finished positions by their closing time, after
  costs), `equity` (the day's last sample) and `change` (what it moved since the last sample before that day, so open
  trades count, less the paper money in `added`: `(time, dollars)` from `paper.paper_refills`). The first day moves
  from `start`, a `(time, equity)` that `equity_at` works out: the last sample up to a time, else the starting equity
  plus the results closed and the paper money added by then. `equity` and `change` are None on a day without a
  sample.
- `slippage_stress`: the net if slippage were `mult` times the model, `net - (mult - 1) x slip_usd`.
  The entry part counts once per position, on the whole position: `notional x entry_slippage_bps / 1e4`
  with the planned notional the broker keeps in `meta["notional"]` (the whole quantity times the entry
  when that is missing or unusable), and none when `meta["maker"]` is True (a maker entry has no
  slippage). Each piece adds its exit part, `qty x entry x exit_bps / 1e4`, with `exit_bps` =
  `stop_slippage_bps` for a stop reason (`STOP_REASONS`), 0 for `partial` and `take_profit` (maker fills
  at the target) and `liquidation`, and `entry_slippage_bps` for every other close (`time, event,
  risk_off, end_of_data, manual`, or an unknown reason). A pure function: no re-run needed. ValueError
  for costs without usable `entry_slippage_bps` and `stop_slippage_bps` (numbers of at least 0) or a
  multiple that is not a finite number.

- A "trade" is a position (all its pieces): `summarize` combines pieces first. A position is every row
  with one `ClosedTrade.id`, deduplicated by (id, piece); a combined row (piece 0) wins over pieces of
  the same id; a position whose last piece is a partial is still open and is left out everywhere. R of
  a position = net / `meta["r_usd"]` (the first usable `r_usd` in piece order); without one, a combined
  row (piece 0) keeps its own `r_multiple` and a position built from pieces has an unknown R (None), and
  an unknown R makes the outcome go by net. Keys: `trades, wins, losses, scratches, win_rate`
  (wins / (wins + losses)), `net, gross, fees, funding, avg_win, avg_loss, profit_factor` (the winning
  nets over the losing nets: 0.0 when every trade loses, None without losses), `expectancy,
  expectancy_r, expectancy_r_se, expectancy_r_ci`
  (bootstrap), `max_drawdown` (dollars), `max_drawdown_pct` (percent of the running peak, 4.2 = 4.2%;
  None when no peak is above 0) and `drawdown_basis` (`"equity"` from the mark-to-market equity series
  when given, else `"closed"` from the closed trades), `best, worst, worst_r, n_worse_1_25r,
  longest_losing_streak, avg_hold_h, liquidations, cost_r` (mean `cost_usd / r_usd` from `meta`),
  `gross_bps, cost_bps` (per position, as a share of notional: `meta["notional"]`, else qty x entry),
  `by_reason` `{code: {n, net, avg_r}}`
  (each piece under its own code; `end_of_data` apart from `time`), `by_symbol, by_side, by_kind,
  by_hour` (local hour of entry), `by_weekday, weekend, by_score_bucket` (10 points wide),
  `post_exit_mfe_r` (median over stop-outs that have it), `viable` (`gross_bps >= 2 x cost_bps`: the
  edge before costs is at least twice the costs, so a little more slippage does not erase it; None
  without trades), `concentration` (`{"symbol", "share"}`: the symbol with the largest share of the
  positive per-symbol net, None when no symbol made money) and `concentrated` (`share > 0.6`: one
  market carries the result), `verdict`. Empty input gives zeros and None ratios, never an exception.
- Rows are data, not trusted blindly: a missing, non-numeric or non-finite money field counts as 0.0
  (an unusable `net` also makes that position's R unknown), group labels are stripped of control and
  format characters (Unicode category C) and cut to 40 characters, and nothing raises on a damaged row.
  A number beyond 1e15 in size is damaged too (no price, size, amount, R or timestamp in seconds comes
  near it, and two of them would overflow a sum); a share or ratio that comes out beyond it (a few
  dollars over a dust notional or `r_usd`) is left out the same way. Wrong arguments (time zone, level,
  costs) raise ValueError: they are the caller's mistake, not market data.
- `bootstrap_ci`: a block bootstrap of `expectancy_r` that resamples whole UTC days of entry (positions
  cluster in time and across correlated symbols), `n` resamples with `random.Random(seed)`; None below
  10 positions with a known R, and None when they fall on fewer than two UTC days (a single block
  resamples to a zero-width interval, which would claim a certainty nobody has).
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
    the leverage bands of 6.8, measured from the fill; a distance on an edge goes to the lower band;
    `unknown` when no distance is found). Only outcomes whose base plan passed (there is a
    `features["books"]["base"]` with a usable `cost_r` of at least 0) are counted. The stop distance is
    read, in order: a stop or `r_dist` on the outcome over its entry (should `ShadowOutcome` gain one),
    the base plan's own `stop_pct` (6.11), then the setup digest's `stop_pct` for the base basis (the
    plan's `basis` when it names one, else the default `stop_basis`): a per-basis map, a plain number,
    or `stop_pct_<basis>`.
  The desk ranks filters only for a code or book with at least 100 removed setups including at least 30
  losses; below that it prints "too early to rank filters".
- `compare` pairs positions by trigger id (a trigger id re-arms, so a repeated id is matched by the
  nearest entry time, within one `trigger_ttl_h`) and returns `{"shared": {"n", "mean_diff_r", "mean_diff_usd",
  "ci", "level"}, "base_only": {"n", "mean_r", "ci"}, "book_only": {"n", "mean_r", "ci"}}` (`ci` from
  the same day-block bootstrap, None below 10 or on fewer than two days). An exit book (`EXIT_BOOKS`:
  same entries, different management) is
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
class Blocked(FeedError)                        # HTTP 451, or a 403 whose body names a region block
class RateLimited(FeedError):                   # HTTP 429 or 418 (and Binance's WAF 403)
    def __init__(self, message: str, retry_after: float | None = None)   # seconds asked for, <= 3600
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
    rest_reach_s: float = 0.0                   # how far back REST serves 1m bars; 0 when it serves none
    async def candles(self, symbol: str, tf: str, start: float, end: float) -> list[Bar]
    async def ctx(self, symbols: Sequence[str]) -> dict[str, MarketCtx]
    async def book(self, symbol: str) -> BookSnapshot
    async def funding_history(self, symbol: str, start: float, end: float) -> list[tuple[float, float, float]]
    async def stream_trades(self, symbols, on_trade: OnTrade) -> None       # until cancelled; never returns
    async def stream_liquidations(self, symbols, on_liq: OnLiquidation) -> None
class BaseSource:                               # venue modules subclass it
    def __init__(self, http: httpx.AsyncClient, connect: Connect | None = None, clock=time.time)
    rest_reach_s: float = 0.0
    dropped: dict[str, int]                     # kind -> malformed rows skipped
    def drop(self, kind: str, n: int = 1) -> None
def num(value) -> float | None; def pos(value) -> float | None; def nonneg(value) -> float | None
def ts_seconds(value) -> float | None           # s, ms, µs or ns (chosen by magnitude) -> seconds
def sane_ts(ts: float | None, now: float) -> bool   # EARLIEST_TS <= ts <= now + MAX_FUTURE_S
def clean_text(value, limit: int = MAX_DETAIL) -> str   # cut to limit, control characters -> spaces
def valid_bar(bar: Bar) -> bool                 # never raises
def ws_error(exc: BaseException, source: str) -> FeedError
# venue modules: hyperliquid.py, binance.py, bybit.py, okx.py
class HyperliquidSource(BaseSource):            # likewise BinanceSource, BybitSource, OkxSource
    def __init__(self, http, connect=None, clock=time.time, *, silence_s: float = 60.0, **venue_options)
    rest_reach_s: float                         # how far back its REST serves 1m bars (values below)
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
    def blocked(self) -> dict[str, str]                             # source -> why, until restart
```

- A kind a source does not list raises `NotImplementedError` and the hub never asks for it. Sources call
  back with canonical symbols (`BTC`, `ETH`, `SOL`). Symbols per venue: Hyperliquid `BTC`, Binance and
  Bybit `BTCUSDT`, OKX `BTC-USDT-SWAP`. The hub imports the venue classes lazily (`HyperliquidSource`,
  `BinanceSource`, `BybitSource`, `OkxSource`), so importing the hub loads no venue module and no
  websocket library (`default_connect` imports `websockets` only when a stream connects).
  `funding_history` returns `(ts, rate, interval_h)` with `ts` in `[start, end)`, oldest first: the end
  is left out, so windows laid end to end never return a settlement twice; for an empty window (`end <=
  start`) the hub asks the venue nothing.
- **base.py rules.** `classify_http`: 2xx ok; 451 blocked; a 403 is blocked only when the first 4000
  characters of its body name a region block in whole words (country, region, jurisdiction, territory,
  restricted location, unavailable for legal reasons, geo-block or geo-restrict; a CDN's name such as
  "cloudfront" is not one); 418 and 429 rate limited; anything else an error. `raise_for` returns on a
  2xx before touching the body (a streamed answer need not be read), and a refusal whose body was never
  read is judged by its status alone (the body counts as ""). `Retry-After` is delay-seconds or an
  HTTP-date measured against the same answer's `Date` header (None without a `Date` that parses, so our
  clock plays no part); a negative or non-finite wait is None, a longer one is cut to 3600 s. `ws_error`
  maps a refused handshake the same way (`Blocked`, or `RateLimited` with the handshake's Retry-After),
  turns our own HTTP proxy's refusal into a plain `FeedError` (never `Blocked` or `RateLimited`: it says
  nothing about the venue), returns a `FeedError` as it is, and raises again whatever is not an
  `Exception` (cancellation included). `default_connect` is `websockets.connect(url, ping_interval=None,
  max_size=2**22, max_queue=4, open_timeout=15, close_timeout=5)`: our own pings, frames up to 4 MiB, at
  most 4 buffered. `num`, `pos`, `nonneg` and `ts_seconds` return None for an int too big for a float.
  `valid_bar` returns False, never raises, for a bool, text or a huge int in a field. `clean_text` cuts
  to `limit` first (bounded work), then replaces C0 and C1 controls (DEL included), the line and
  paragraph separators (U+2028, U+2029), the bidi controls (U+061C, U+200E, U+200F, U+202A-U+202E,
  U+2066-U+2069) and lone surrogates with spaces, and strips whitespace from both ends.
- Every stream keeps its connection alive the venue's way (Hyperliquid, Bybit and OKX send their ping
  on a schedule; Binance's server pings and the websockets client answers by itself, so it sends none)
  and treats `silence_s` (60 s) without any message as a dead connection: `recv` is wrapped in a timeout
  that raises `FeedError`, and the hub reconnects. Constructor options beyond `http, connect, clock` are
  keyword-only, and an unknown one raises `TypeError`. `venue_options` as built: Hyperliquid `ping_s`
  (30) and `sleep`; Binance `rest_url` and `ws_url` (https:// and wss:// bases) and `depth_limit` (5, 10,
  20, 50, 100, 500 or 1000; default 1000); Bybit `ping_s` (20), `sleep` and `ws_url`; OKX `ping_s` (25),
  `sleep` and `ws_url`. The hub builds every venue with its defaults (`cls(http, connect=connect,
  clock=clock)`). `rest_reach_s` (on the protocol and `BaseSource`, default 0): Hyperliquid 5000 minutes
  of 1m bars (`candleSnapshot` serves the latest 5000 bars of each interval), Binance 30 days (the
  practical paging limit we use), Bybit and OKX 0 (liquidation-only, no REST history).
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
- A source that raises `Blocked` (HTTP 451, or a 403 whose body names the region) is off for the rest of
  the run, for bars and liquidations alike: there is no retry setting (revision 2.5 removed
  `blocked_retry_hours`, section 4), since a region does not unblock itself. It is logged once and asked
  nothing more; its status reads "blocked in this region (HTTP 451); skipped until restart" (the venue's
  own status: 403 when that is what it sent); `blocked()` returns a copy of `{source: why}`; it is left
  out of `liq_sources()`; and a blocked bar venue fails over at once instead of after `venue_failover_s`.
  Errors back off exponentially (1 s doubling to 60 s). Rate limits back off at least 30 s, or the
  `retry_after` the venue asked for when longer (at most 3600 s).
- **Trades and gaps**: one stream for all symbols on the bar venue. The hub tracks, per symbol, the
  minute of the last trade it delivered. On every reconnect (however short), and whenever a trade arrives
  after one or more whole minutes without one, it holds the symbol's new trades and backfills 1m bars
  from REST from the minute of the last trade it delivered (inclusive; the minute after it when REST
  already delivered that minute) to the current minute (exclusive), as far as REST can serve it complete:
  a minute is asked for only `SETTLE_S` (5 s) plus the venue's lag (below) after it closed. After a
  reconnect the hold also waits for the minute the stream came back in to close, and backfills it: that
  minute is the venue's (the receive time less the median skew), because a venue may resend older trades
  on subscribe while the minute of the drop is still missing some. The bars go out first through
  `sink.on_bars(symbol, "1m", bars, replayed=True)`, then the minutes the REST range covered without a
  bar through `sink.on_empty(symbol, start, end)` (the engine calls `BarStore.clear_gap` and handles the
  derived bars it closes as it handles `flush`'s, a decision bar among them decided as of its `tf_end`
  while that decision is still fresh, 6.1, 6.21), then the held trades in order; a held or resent trade
  in a minute REST already delivered is superseded by the venue's bar (counted, never delivered). An
  answer that lacks a minute we saw trades in, or had a row refused, is incomplete and retried, never
  read as empty; and a backfill starts after the minutes a kept range holds (below), so no minute is
  delivered twice. The backfill is retried with backoff for up to `gap_buffer_s` (120 s) after its last
  minute settled; if it still fails, the held trades are released, the range is kept, the gap stays
  recorded in the BarStore, and entries stay blocked until the gap is 60 minutes old (6.6). While a
  backfill runs, at most `HOLD_MAX` (20,000, about 5 MB) trades are held per symbol; at the cap the
  oldest is dropped and counted (status: "N held trades dropped at the buffer cap") and the range widens
  to cover its minute, so the venue's bar replaces it. A stream that delivers no message for `silence_s`
  is treated as dead and reconnected. While a symbol's stream is down, its trades row in `status()` is
  not ok, and the engine does not flush that symbol.
- **Failed ranges are retried, and late bars still count.** The hub keeps each range it could not
  backfill (merged with overlapping ones, with the minutes it saw trades in) and retries it every 60 s
  while REST still reaches the range's start: `min(rest_reach_s, 24 h)`. A range already outside that
  window when it is kept (every range of a venue whose `rest_reach_s` is 0) is reported lost at once;
  at most 48 ranges are kept, and past that the oldest is reported lost rather than forgotten. Bars
  that arrive this way are older than the last closed 1m bar: the hub delivers them through
  `sink.on_bars(symbol, "1m", bars, replayed=True)` and the engine treats every bar at or before its
  last processed minute as **late**: it saves the bar, leaves the BarStore as it is (its derived bars
  already closed; the gap record stays until it ages out), and passes it to every Book's
  `on_late_bar` and the shadow's, so a stop that was hit inside the hole is still taken (6.10, worst
  case). Minutes the retry shows empty go through `on_empty` as usual. A range that leaves that window
  unfilled is reported once through `sink.on_gap_lost`; the engine closes every book's open position on
  that symbol opened before the range ended with `Book.close(symbol, px, ts, "risk_off",
  meta={"gap_unreplayable": True})` (6.11), `px` being the worse of its stop and the next price, which
  `close` then moves against the position like any market close (what happened inside the hole is
  unknown, so the worst case is assumed; a paper result that can no longer be checked is not kept open),
  and health lists the range. A venue switch first delivers the trades the
  old venue still held, as they came, then calls `sink.on_venue`, then reports lost at once every range
  the old venue can no longer fill: its kept ranges, a hold still running (from its start to past the
  last held minute) and, when its stream was down, the outage from its last delivered minute to the
  current minute (the new venue's bars never fill another venue's hole).
- `sink.on_trade(symbol, trade, recv_ts)` passes the receive time so the BarStore can measure skew; a
  held trade keeps the time it was received, never the time it is released. The hub measures the venue's
  lag itself: receive time minus trade time, clamped to +-300 s, the last 64 samples per symbol, taken
  only from a trade newer than every trade received for that symbol (one sent again on subscribe, or
  late, would look minutes old). The median sets when REST is asked for a minute (`SETTLE_S` plus the
  lag when positive) and which minute the venue is in at a given receive time.
- Polls: ctx every 15 s (one `ctx(symbols)` call for all symbols; inside it Binance asks per symbol),
  book every 10 s per symbol.
- `status()`: one row per (source, kind): each bar source's candles, the venue's trades as one row per
  symbol (named in `FeedStatus.symbol`; the detail carries no symbol prefix), ctx, book and funding, then
  each liquidation source. Every other row is a whole-source row (`symbol` ""). `last_ts` is our clock's
  time of the last good message or answer.
- **Seeding** (the engine, through `backfill`, which serves the venue's native intervals 1m, 5m, 15m, 30m,
  1h, 4h and 1d only, ValueError otherwise; it rounds `start` up to the timeframe, never before
  `EARLIEST_TS`, and serves at most 100,000 bars a call): with the seam U (6.1), 5m, 15m, 30m, 1h, 4h and
  1d bars with `tf_end <= U`, enough for section 5 plus 10% (5m: 7000 bars, about 24 days, so the volume
  baseline starts with its weekday slots full and its weekend slots usable: every seeded 5m bar is added
  to it in order through `rolling_volume`; 1d: 800 bars); the engine makes 10m with
  `resample(seeded_5m, "10m", until=U)` (6.1), and `seed("1d")` builds and closes 1w and 1M itself (6.1;
  1w and 1M are never seeded directly); then the 1m bars from U to now go through `on_bar_1m`, and each
  5m bar they close feeds the baseline. Paging as the venue requires. Hyperliquid serves only the latest
  5000 bars of each interval, so there a seed that wants more starts short and fills from live bars: the
  5m seed holds at most 5000 bars (about 17 days, less the bars after U), which still fills the weekday
  slots, but a weekend slot can start below the 5 samples `volume_z` needs (section 5). A 1m backfill
  whose last bar ended within the last hour anchors the gap rule until the symbol's first trade, so the
  minutes between the start-up replay and the first trade are backfilled (`on_bars`, `replayed=True`).
- **Liquidations**: every configured liquidation source runs at once (Binance `!forceOrder@arr`, Bybit
  `allLiquidation.<SYM>`, OKX `liquidation-orders` SWAP). Binance sends at most one liquidation per symbol
  per second, so its totals are a floor; reports say so. From a US VM none of them may connect; then `liq`
  is `{}`, the cascade guard runs on price shock alone, and health says "liquidations unavailable:
  price-shock guard only". `liq_sources()` maps each liquidation stream that is up (it delivered a
  message, or has stayed connected `LIQ_SETTLE_S`, 30 s) to the time its current connection started. A
  stream that drops leaves the map at once, and its reconnect comes back with the new start time, so its
  6-hour warm-up (6.6 rule 4) starts again; a source blocked in this region is never listed; after the hub
  stops, no stream is listed. The engine copies the map into `InputState.liq_since` (6.21), and
  `features.py` counts a source only once that warm-up is over.
- Validate every field (finite, positive prices and sizes, sane timestamps); drop bad rows and count
  them. One bad message never kills a stream. The hub checks again what it delivers: trades, ctx, books,
  liquidations and funding rows need a `sane_ts` time (funding also |rate| < 1 and 0 < `interval_h` <=
  24), and every bar passes the hub's own check before `on_bars`: a closed `Bar` of the bar venue (`src`
  empty or the venue's; the hub stamps it), an open time on the timeframe's boundary inside the window
  asked for (never before `EARLIEST_TS`), a period that has ended on our clock, the first copy of each
  open time, and `valid_bar`. Sink callbacks are synchronous: one that raises is counted and logged
  (status shows the engine errors) and never stops a feed; one that returns an awaitable is refused
  (TypeError).
- **Hyperliquid**: `POST https://api.hyperliquid.xyz/info` with `candleSnapshot` (the venue serves only
  the latest 5000 bars of each interval: one request asks for at most 5000, one call pages at most 20 such
  windows and the newest win, so a range reaching further back comes back short; intervals 1m 5m 15m 30m
  1h 4h 1d only, ValueError otherwise: checked live in December 2026, its weekly bars open on Thursdays
  and its `1M` bars are fixed 30-day periods, so the desk builds 1w and 1M from 1d bars; no taker-buy
  volume: `buy_v=None`), `metaAndAssetCtxs` (mark `markPx`, oracle `oraclePx`, `midPx`, hourly `funding`,
  `openInterest`, `dayNtlVlm`, index-aligned with `universe`; a length mismatch is refused), `l2Book` (the
  full-precision book first, which is the answer when its 20 levels already span +-0.5% of the price;
  otherwise an aggregated book, `nSigFigs` chosen from the mid, gives the depth and the exact best bid and
  ask replace its first level on each side, since aggregation alone would widen a one-dollar spread to a
  whole step; a merge that would cross keeps the full-precision book; the rounding, bids down and asks up,
  was checked live in December 2026), `fundingHistory` (`coin`, `startTime` and `endTime` ms; at most 500
  rows an answer, so the next page starts just after the last row returned, at most 100 pages a call; each
  row is a few milliseconds past its hour and kept as sent). WebSocket `wss://api.hyperliquid.xyz/ws`,
  subscribe `{"method":"subscribe","subscription":{"type":"trades","coin":"BTC"}}`, messages
  `{"channel":"trades","data":[{"coin","side","px","sz","time",...}]}`; `side` "B" = taker bought, "A" =
  taker sold (checked live in December 2026 against the quote of the moment); send `{"method":"ping"}`
  every 30 s. Ignore `users`, `hash` and `tid`. The plain-text greeting "Websocket connection
  established." is not a malformed message, and a `{"channel":"error"}` message keeps its cleaned text in
  the source's `notice` (informational).
- **Binance USD-M**: `https://fapi.binance.com` `/fapi/v1/klines` (index 9 = taker-buy base volume, index
  8 = trade count; intervals 1m 5m 15m 30m 1h 4h 1d 1w 1M, weeks open Monday 00:00 UTC, and `1M` is
  calendar-based, which is why it is not in `TF_SECONDS`), `/fapi/v1/premiumIndex` (`markPrice`,
  `indexPrice`, `lastFundingRate` = the rate accruing now, `nextFundingTime`) and `/fapi/v1/openInterest`,
  each asked once per symbol (the all-symbols answer is over 100 KB a poll); the ctx has no `mid` and no
  `day_volume_usd` (both None), and open interest must be above 0 (`oi_change_1h` divides by it);
  `/fapi/v1/depth` (`depth_limit` levels), `/fapi/v1/fundingRate` (history; each row's interval from the
  spacing to the settlement before it, else fundingInfo), `/fapi/v1/fundingInfo` (interval when not 8 h;
  kept an hour, asked again sooner when `nextFundingTime` does not fit, at most once a minute); WebSocket
  `wss://fstream.binance.com/stream?streams=btcusdt@aggTrade/...` (`m` true = buyer was maker = taker
  sold; no client ping: the server pings every few minutes and the websockets client answers),
  liquidations `wss://fstream.binance.com/ws/!forceOrder@arr` (`o.S == "SELL"` = a long was liquidated).
  HTTP 451 = blocked, and so is a 403 whose body names the region (the first 4096 bytes are read;
  `classify_http`'s rule, which a CloudFront geo-block page meets). Any other HTTP 403, from REST or at
  the websocket handshake (unless our own proxy sent it), is Binance's WAF limit, a `RateLimited` that
  waits the `Retry-After` it sent (delay-seconds, or an HTTP-date measured against the answer's `Date`; at
  most 3600 s), else 120 s. From a restricted region the websocket accepts the connection, even
  acknowledges a subscription, and then sends nothing, so each stream first asks `GET /fapi/v1/ping`
  (weight 1): only a `Blocked` answer stops it; any other failure lets the stream try.
- **Bybit v5**: `wss://stream.bybit.com/v5/public/linear`,
  `{"op":"subscribe","args":["allLiquidation.BTCUSDT"]}`; rows `{"T","s","S","v","p"}`; `S == "Buy"` = a
  long was liquidated (checked live in December 2026: pushes with `S` "Sell" carried a bankruptcy price
  above the mark, which only a liquidated short has); `p` is the bankruptcy price, not the fill. Ping
  `{"op":"ping"}` every 20 s. A refused handshake goes through `ws_error`, as OKX's (revision 2.5): HTTP
  451, or a 403 whose body names the region, is `Blocked`; any other 403 (a CloudFront WAF or rate
  refusal, an error page) is a `FeedError` the hub retries, since a passing refusal must not cost the run
  a liquidation source; a 403 from our own HTTP proxy never counts. websockets 14 and later keep the
  refused handshake's body that this reads (`requirements.txt`: `websockets>=14`, section 9).
- **OKX v5**: `wss://ws.okx.com:443/ws/v5/public` (port 443, not the documented 8443: checked live in
  December 2026, it completes the same subscription and streams the same channel, and it passes HTTPS
  proxies and firewalls that open no other port),
  `{"op":"subscribe","args":[{"channel":"liquidation-orders","instType":"SWAP"}]}`; keep `instId` in
  `BTC-USDT-SWAP, ETH-USDT-SWAP, SOL-USDT-SWAP`; `details[].posSide` (or, in net mode, `side == "sell"`
  for a long) gives the liquidated side; `sz` is contracts (BTC 0.01, ETH 0.1, SOL 1 per contract, checked
  live in December 2026; fractional contracts occur); `bkPx` is the bankruptcy price. A record can arrive
  long after its own time (seen live: 20 minutes, and once a batch over an hour and a half old); it is
  passed on with the venue's time, so totals must place it by that time, never by its arrival (6.21). Send
  `"ping"` text every 25 s. A refused handshake goes through `ws_error`.
- **Funding settlement** (engine): settle at UTC multiples of the bar venue's `funding_interval_h` using
  the latest `funding_rate` seen before the settlement time; when that ctx is older than
  `stale_after_s.ctx`, the last known rate with `meta.funding_estimated`. The settled rate is stored
  (`settlements`) and becomes `funding_8h`. Hyperliquid's `fundingHistory` rows come a few milliseconds
  past the hour and are passed on as sent: the engine, still to be built, must place them on the hour
  (requirement 8 of 6.21); `history.read_funding` already rounds Binance Vision's to the whole second,
  which lands them on the settlement (6.16).
- Tests use trimmed JSON fixtures (rule 7) and `httpx.MockTransport`; WebSockets go through an injected
  `connect`. No real network.

### 6.15 news.py and polymarket.py — data/perps-intel.sqlite (observation first)

```python
class NewsMonitor:
    def __init__(self, ncfg: dict, http: httpx.AsyncClient | None, path: str | Path,
                 clock=time.time, sleep=asyncio.sleep)
    async def poll_calendar(self) -> int                                     # events kept
    async def poll_headlines(self) -> int                                    # new items stored
    async def run(self) -> None
    def upcoming(self, now: float, hours: float = 24) -> list[dict] | None    # None = unknown, [] = none
    def calendar_until(self) -> float | None                                 # end of the covered days
    def features(self, symbol: str, now: float) -> dict                       # Snapshot.news or {}
    def recent(self, n: int = 5, since: float | None = None) -> list[dict]
    def status(self) -> list[FeedStatus]                                     # forexfactory, rss
    def close(self) -> None                                                  # safe to call twice
class PolymarketWatch:
    def __init__(self, pmcfg: dict, http: httpx.AsyncClient | None, path: str | Path,
                 clock=time.time, sleep=asyncio.sleep)
    async def poll(self) -> int                                              # distinct markets kept
    async def run(self) -> None
    def features(self, now: float) -> dict                                     # Snapshot.polymarket or {}
    def top(self, now: float, n: int = 4) -> list[dict]
    def status(self) -> list[FeedStatus]
    def close(self) -> None
```

- The section passed in carries `stale_after_s` (and, for news, `after_min`); the engine builds it as
  `{**pcfg["news"], "stale_after_s": pcfg["stale_after_s"], "after_min": max(after minutes over
  events.windows_min)}` (90 at the defaults), and `{**pcfg["polymarket"], "stale_after_s": ...}` for
  polymarket; a key left out keeps its shipped default. `http=None` opens the file read-only and never
  polls (desk, `perps status`). Both classes share the file in WAL mode, one connection per class, and
  follow the 6.12 connection rules (explicit `BEGIN IMMEDIATE ... COMMIT` per write, never held across an
  `await`, `busy_timeout` 250 ms; read-only opens by URI with `mode=ro`, the first look with
  `mode=ro&immutable=1` so it takes no lock and leaves no -wal or -shm file, and they never create the
  file or run writing pragmas). A writer judges the file read-only first, then checks the version again
  inside its first `BEGIN IMMEDIATE`; a new file (missing, or 0 bytes) gets the schema and `user_version
  = 1`, then `journal_mode = WAL` and `synchronous = NORMAL`. `StoreError` ("the intel file ... ; it was
  left as it is"), with the file and its folder unchanged, for: a path that is not a regular file, a
  file under 512 bytes or without the SQLite header, a non-zero `application_id`, tables this code did
  not make (with no schema version, or a layout that is not this code's), a schema version other than 1,
  and a missing or empty file with a leftover -wal beside it. A reader that finds no file yet, or one
  still being created, opens nothing and tries again at its next read; a refusal shows in its status.
  Each class keeps a private `waits` row in its meta table (URL -> our clock time before which that URL
  is not asked again), written with every status write, so a restart keeps a wait an answer asked for;
  `user_version` stays 1.
- The constructors check section 4's bounds again before touching the file (ValueError): https URLs
  with a host only; `calendar_poll_s` >= 300; `rss_poll_s` and `poll_s` >= 30; at most 20 feeds
  (repeats dropped); `max_items` 10..10000; `keep_per_group` 1..50; a group named `fed_cut_next` or
  `fed_cut_d24h` (it would hide that feature), and a keyword without a letter or digit, are refused.
- Polling: `run()` polls until cancelled; a bad poll shows in `status()` and never ends the loop. The
  next poll comes one interval after a success, and 60 s doubling (never past the interval) after
  failures. A restarted writer polls at once when its stored status shows a failure or no good poll,
  else when the last good poll is one interval old (never later than now plus one interval), and keeps
  any saved wait. A region block (HTTP 451, or a 403 naming a region) reads "blocked in this region
  (HTTP n)" and that URL is not asked again for 3600 s; HTTP 429 or 418 waits `max(900 s, min(Retry-After,
  3600 s))` (Retry-After in seconds). A failed poll, an empty answer (`[]` from Forex Factory or
  Polymarket) included, keeps the old data (it ages out on its own) and the status says why; one that
  failed on the file itself is not saved a second time (one 250 ms busy wait, not two). Answers are
  capped: calendar 2 MB, each feed 4 MB and 200 items, Polymarket 8 MB and 1000 rows an answer.
- Calendar: Forex Factory weekly JSON (`title, country, date` ISO with offset, `impact, forecast,
  previous`). Keep the rows whose country is `USD` and impact `High`, compared ignoring case and
  surrounding spaces; store `kind = events.classify(title)`. A poll replaces the stored events of the New
  York days its answer covers (every readable row counts, other countries included), and saves the end of
  those days (midnight after the last one, New York time) in the same write, as `news_meta` key
  `calendar_until`. Forex Factory publishes the current week only (rows Sunday to Friday, New York time),
  so that end is normally Saturday 00:00 New York.
- `upcoming(now, hours)` returns the stored events with `now - 60 x after_min <= ts <= now + 3600 x
  hours`, oldest first, as `{"title", "ts", "impact", "kind"}` (the lower bound keeps an event whose
  after-window still covers `now`, so `EventCalendar` sees that it is inside the window). It returns
  **None, never `[]`**, when the calendar was never fetched, could not be read, or its last successful
  poll is older than `stale_after_s["calendar"]` on the monitor's own clock, and when `now` is at or past
  the end of the New York days the last good answer covered (`calendar_until`): until the new week's
  answer arrives, a fresh copy of the old week says nothing about the next days, so this None is expected
  every weekend, not an outage. A file written before that end was saved answers as before; a stored end
  that cannot be read gives None. `[]` means fresh with nothing in range; a long `hours` can reach past
  the covered days, and rows there are only those stored. `NewsMonitor` has no event state of its own:
  `EventCalendar.state(now, upcoming(now))` is the only place windows are applied (6.5).
- `calendar_until()` (revision 2.5) returns that end while the calendar is fresh, else None (never
  fetched, stale, no end saved, or one that cannot be read). `upcoming()` answers None from that moment
  on; the desk uses it to say how far "nothing high-impact" reaches (6.20).
- `features(symbol, now)` returns `{}` when headlines are unavailable or stale (or the symbol is not one
  we tag), else `{"count_1h"` (headlines naming the asset first seen in the last hour during normal
  polling), `"sentiment_1h"` (their mean sentiment, None when there are none), `"security_alert"`
  (bool, below), `"top"` (the newest of them as `{"title", "first_seen", "categories"}`, or None)`}`.
  Items of unknown age never count as news here (each stored item carries a `fresh` flag): those of a
  feed's first poll, and those first seen after the feed had no good poll for more than `max(30 min, 2 x
  rss_poll_s)`, since a backlog would look like a burst of news. They still raise `security_alert`.
- Headlines: the configured RSS/Atom feeds, parsed with `defusedxml.ElementTree` only. Each item's
  `first_seen` is when we first saw it (the publisher's date is kept separately and never used for
  decisions); dedupe by a hash of guid, else link, else title. Tags: assets (`BTC|bitcoin|bitcoins`,
  `ETH|ethereum|ether`, `SOL|solana`, word-bounded, case-insensitive) and categories (`regulation, etf,
  security, macro, market, listing`); a small lexicon gives sentiment -1..1. `security_alert` = a
  security-category headline naming the asset first seen in the last 30 minutes, fresh or not.
- Polymarket: `GET {url}?active=true&closed=false&order=volume24hr&ascending=false&limit=100`. Gamma
  answers at most 100 rows whatever `limit` asks (live, 2026-12-18: `limit=200` gave 100), so a full first
  page is followed by one more, for the 200 busiest markets: by `offset` for the legacy list of
  `/markets`, by the answer's `next_cursor` as `after_cursor` for `{"markets": [...], "next_cursor"}` of
  `/markets/keyset`, which is the default `url` since revision 2.5 (`/markets`, deprecated by Polymarket,
  still works when set by hand). The first answer failing fails the poll; the second failing keeps the
  first page and any wait it asked for, and the status says "page 2 failed: ..."; of an id on both pages
  the first page's row wins. `outcomes` and `outcomePrices` arrive as JSON-encoded strings; parse
  defensively (equal lengths, every price within 0..1, a volume finite and not negative; a closed,
  inactive or unreadable row is skipped, and of a repeated id the first row wins). A market's id is its
  text id cut to 100 characters, or its integer id below 99 digits, else `slug:` and its slug. Keep
  markets whose question matches a group's keywords: case-insensitive on the space-padded question with
  punctuation read as spaces, each keyword matching at a word start (one ending in a space must be the
  whole word), so "ETH," matches `eth` while "Beth", "method" and "wBTC" match nothing. Per group the
  `keep_per_group` busiest by 24h volume (unknown volume last) are kept and shown, and up to twice that
  many are snapshotted, so a market that climbs into the top already has its history; markets that have
  ended are dropped, and markets ending within 24 hours are excluded from the `btc`, `eth` and `sol`
  groups (they are priced off the spot price and confirm nothing). `poll()` returns the number of distinct
  markets kept. Snapshot every poll; `d1h`/`d24h` are changes of the first outcome's price against the
  latest snapshot at or before `now - 1 h` (`now - 24 h`), None when that snapshot is older than that by
  more than half the horizon. `fed_cut_next`: the price of the soonest-ending fed market still open whose
  question has a word starting with "cut" or "decrease" (None if none); its candidates are every fed-group
  match with a known end date, the 20 soonest-ending tracked and snapshotted whatever their volume;
  `fed_cut_d24h`: that market's `d24h`. `features(now)` returns `{}` when stale or never polled, else one
  list per group (`[{"question", "price", "d1h", "d24h", "volume_24h", "end_ts"}]`, at most
  `keep_per_group`, busiest first, each with a snapshot at or before `now`) plus `"fed_cut_next"` and
  `"fed_cut_d24h"`. `top(now, n=4)` lists the n most notable markets `features()` shows, as its rows plus
  `"group"`: the largest absolute `d24h` first, then the larger 24h volume, then the question; an unknown
  change comes after every known one, and a market kept by two groups is listed once, under the first
  configured group; `[]` when stale.
- Retention: headlines at most `max_items` (the newest by first sight), their dedupe keys 30 days and at
  most 50,000, calendar rows 30 days, Polymarket snapshots 7 days.
- Observation only: news and Polymarket go into `Decision.features` and the shadow outcomes, and
  attribution reports their buckets. `news_guard: enforce` (or any Polymarket rule) needs at least 100
  shadow trades showing a difference larger than two standard errors first.
- All text from feeds is untrusted: length-limit it (titles and questions <= 200 characters), strip
  control and format characters (every Unicode category C character: bidi overrides, zero-width
  characters, lone surrogates), keep it on one line, and never treat it as instructions or markup.

### 6.16 history.py

```python
BASE = "https://data.binance.vision/data/futures/um"
class HistoryError(RuntimeError)                 # a download problem worth stopping for
class DownloadResult(list):                      # the paths on disk, in request order, plus:
    fetched: list[Path]; present: list[Path]     # downloaded now / already there and verified
    missing: list[str]; failed: list[str]        # 404: not out yet, or before the listing / checksum mismatch
class ReadResult(list):                          # rows sorted by time, one per time, plus:
    files: int; bad_files: int; malformed: int; duplicates: int
REUSED_TICKER_SINCE = {"PUMPUSDT": 1_752_105_600}             # 2025-07-10 00:00 UTC: bars before it are another coin's
def pair(symbol: str) -> str
def kline_files(symbol, tf, start: date, end: date) -> list[tuple[str, str]]   # (url, rel) pairs
def metrics_files(symbol, start, end) -> list[tuple[str, str]]
def funding_files(symbol, start, end) -> list[tuple[str, str]]
def backtest_files(symbol, start: date, end: date, warmup_days: int) -> list[tuple[str, str]]
async def download(files, dest: Path, http, verify: bool = True) -> DownloadResult
def read_klines(paths) -> ReadResult                          # of Bar
def iter_klines(paths) -> Iterator[Bar]                       # streaming, time order, de-duplicated, no counts
def read_metrics(paths) -> ReadResult                         # of (known_at = row time + 300 s, open interest base)
def read_funding(paths) -> ReadResult                         # of (ts to the second, rate, interval_h)
```

- Klines carry `src="binance"`.
- Every file list is `(url, rel)` pairs: the URL under `BASE` and the relative path the file takes under
  `dest` (the site's own layout). `kline_files` gives one monthly file per calendar month wholly inside
  `[start, end]` (both days included) and daily files for the days left over; `metrics_files` one daily
  file per day; `funding_files` one monthly file per month the range touches (funding is published by
  month only). There are no 10m klines (ValueError: download 1m and resample).
- `backtest_files`: 1m klines for `[start - 2 days, end]`; 5m, 15m, 30m, 1h and 4h klines for `[start -
  warmup_days, start)` (none when `warmup_days` is 0; it must be a whole number of days); 1d klines for
  `[start - 1700 days, end]`; metrics and funding for `[start - warmup_days, end]`; without repeats, in
  that order. No listing date is guessed: files from before a symbol was listed answer 404 and come back
  in `download()`'s `.missing`, like files not published yet.
- A ticker the site has used for two coins is read from the second coin's first day
  (`REUSED_TICKER_SINCE`): in a kline file named as the site names it, bars that open before that time are
  left out by both readers and are not counted as malformed. PUMPUSDT was another token's until 13 June
  2025, then held bars without a trade, and has been pump.fun's PUMP since 10 July 2025; read whole, its
  daily file gave PUMP another coin's history, and a backtest counted PUMP as ready for the 1d ATR three
  months early. This is the only listing fact the module holds, and it is read off the files themselves.
- `download` takes https URLs only, at most 4 requests at once, and writes atomically; with `verify`
  each file's sha256 must match the published `.CHECKSUM` (a mismatch is deleted and listed in
  `.failed`), and a verified file gets a `.sha256ok` marker so a later run re-hashes it without the
  network. Any other HTTP answer or a network failure raises `HistoryError` (files finished before it
  stay).
- `read_metrics` returns the time each row became known: its `create_time` (UTC text such as
  "2025-01-15 00:05:00", or an epoch number) plus 300 seconds (one period later), unless a test against
  `/futures/data/openInterestHist` proves the stamp is the snapshot instant (VERIFY: still open). Open
  interest (`sum_open_interest`) must be above 0. Like every reader it returns its rows sorted by time,
  one per time, whatever order the files hold them in.
- `read_funding` reads `calc_time` (ms or µs), `funding_interval_hours` and `last_funding_rate`; the
  settlement time is `calc_time` rounded to the whole second, since the files stamp it a few milliseconds
  late (2026-11 BTCUSDT: 40 of 90 rows 1-5 ms late), which lands it on the settlement, a UTC multiple of
  the interval, as the live engine settles. A rate may be zero or negative and must be below 1 in size;
  an interval must be above 0 and at most 24 hours.
- `iter_klines` reads the zips one at a time and yields bars in time order across files (files sorted by
  period, a day before the month that starts on it), skipping a bar at or before the last one yielded
  (of overlapping files the first in period order wins); nothing larger than one file's rows is held and
  nothing is opened before the first bar is asked for. Rows are checked as `read_klines` checks them (a
  row from outside its file's period included); names that mix symbols or timeframes raise ValueError at
  once. It returns bars only: malformed rows and unreadable files are logged, not counted, so a caller
  that needs the counts (to know a file was read whole) reads that file with `read_klines([path])`, and
  missing minutes show only as missing bar times.

### 6.17 charts.py

```python
def desk_chart(bars: dict[str, list[Bar]], trades: Sequence[ClosedTrade], positions: Sequence[Position],
               profit: dict[str, list[tuple[float, float]]], now: float, tz: str, title: str, *,
               hours: float | None = None, profit_days: float = 7.0) -> bytes | None
def equity_chart(series: dict[str, list[tuple[float, float]]], title: str, tz: str) -> bytes | None
def price_label(symbol: str, value) -> str          # the desk's price text; desk.py uses it too
def marks(symbol: str, trades: Iterable[ClosedTrade], positions: Iterable[Position], start: float,
          end: float) -> dict[str, list]           # what one candle panel marks, worked out without matplotlib
```

matplotlib `Figure` + Agg canvas only, never pyplot, imported lazily. Both renderers return None when
matplotlib is missing, when there is nothing to draw (no bar and no result inside the window), or
when drawing raises (logged); the caller then sends its text without a picture.

- **Desk chart**: dark, large type, portrait 1280 x 1600 px. One candle panel per key of `bars` (at most
  6), then the profit panel. A panel shows the last `hours` of the bars passed (`report.chart_hours`'s
  default when `hours` is None or not positive). EMA20/EMA50 use closed bars only, settled on at most 250
  bars before the window. Bars are cleaned first: a bar with a missing, non-finite or non-positive price,
  or a time after `now`, is dropped; `h` and `l` are widened to cover `o` and `c`; one bar is kept per open
  time. The candle width is the median spacing of the last 60 bars (60 s to 1 day). A panel without a bar in
  the window says "SOL: no bars in the last 24 h (n/a)".
- Panels are laid out in pixels: `TITLE_GAP_PX` (56) between two candle panels, room for one title row, and
  `PANEL_GAP_PX` (105) under the last one for its times and the profit panel's title, plus 18 pt per row of
  account names; candle panels share what is left with the profit panel 3 to 2. Six panels are about 140 px tall
  each.
- Panel title: `SOL 15m · 187.42 · +1.25% 24h` (last close, change from the window's first open, and the hours
  shown, in days from two days on: `7d`). The last close also sits in a tag right of the plot, green when the last
  bar closed up, red when it closed down; the price range widens just enough (`TAG_HALF_PX`) to keep the tag beside
  its own panel.
- `marks()`: entries (▲ long / ▼ short) of the trades and open positions opened inside the window, once per
  position however many pieces repeat it; exits (✕) of the trades closed inside the window, green when
  `net >= 0`, red when below, grey when `net` is not a number; and, for each open position of the symbol,
  dashed lines at its entry and stop.
- No text stands on a candle: an open position is written at the right end of its panel's title row, level with
  the title and ending under the date (`PAGE_RIGHT`), each part in its line's color: `long 187.42 · stop 184.90`. A
  second book's position in the coin follows it; a third is counted, `+1`.
- Price scale, on the right: three to five levels at least 40 px apart, none within 12 px of a panel edge,
  preferring levels 60 px apart, then a round step (1, 2, 2.5 or 5 x 10^k) over a finer one (1.5, 3, 4, 6 or 8),
  then four labels. A panel too short for three such levels gets two or one, never a crowd; matplotlib's own three
  steps when no step fits. A level within 24 pt of the last-price tag has no label (its gridline stays): the tag
  shows that price.
- Legend at the top: EMA20, EMA50, long entry, short entry, exit win, exit loss, open entry, stop. The
  title, cleaned and at most 60 characters, at the top left; the time of `now` at the top right as
  `Fri Dec 18 10:00 PST`.
- Times in `tz` (an unknown name falls back to UTC); the axis label names the zone, `time (PST)`. Up to 24
  hours shown: ticks on whole hours, `14:00`; up to 72 hours: `Thu 14:00`; longer: one tick per day, `Fri
  Dec 18`. The hour step is the smallest of 1, 2, 3, 4, 6 and 12 that gives at most 9 ticks.
- Profit panel, "Paper profit by book · last 7 days": what each account passed in `profit` made over the last
  `profit_days`, in dollars, over a line at $0. The names, each with its latest amount (`Long holds  +$94`), stand
  in rows of four between the panel's title and its frame, never on a line; one tick per day, `Fri Dec 18`; a curve
  is thinned to about 1,500 points that keep each stretch's low and high. Line colors of neighbouring names stay
  apart for color-blind eyes.
- `equity_chart` (backtests): 1280 x 800 px, every book's equity over its whole range, with matplotlib's concise
  date labels.
- `price_label`: thousands separators; BTC 0 decimals, ETH and SOL 2; any other symbol by size (0 decimals
  from 1,000, 2 from 1, four significant digits below 1); "n/a" when it is not a finite number.
- Text on the chart is cleaned: control characters and emoji are dropped (the font has no emoji), and `$`
  is escaped so matplotlib never reads it as math.
- The desk passes `hours = report.chart_hours`, the title `CTMC Desk · Paper` (the corner already gives the
  time), the `base` book's stored pieces (`store.trades("base", since)`) and its open positions, the
  `chart_tf` bars since `now - 3600 x chart_hours - 250 x TF_SECONDS[chart_tf]` (the extra bars warm the
  EMAs), and what each account of the hourly text made over the last 7 days, under its name there: base and the
  books of `alerts.trade_books` that may open trades, then the "follow the buyers" account while it is on. A line
  counts from the account's equity 7 days ago (or from where the account starts) and leaves out the paper money
  added since. While base is left out of `open_books`, the other reported books take its place in the candle panels
  too. Coins with an open trade come first, the newest trade's coin before the others.

### 6.18 backtest.py

```python
@dataclass
class BacktestData:
    symbol: str
    bars_1m: Callable[[], Iterator[Bar]]          # streams 1m bars from the seam (time order)
    seeds: dict[str, list[Bar]]                   # tf -> closed bars that end at or before the seam
    oi: Sequence[tuple[float, float]] = ...       # (known_at, open interest), compact arrays
    funding: list[tuple[float, float, float]] = ...   # (ts, rate, interval_h)
    seam: int | None = None; start: float | None = None; end: float | None = None; venue: str = "binance"
    complete: Callable[[int], bool] | None = None # minute -> its 1m file is complete (None: every hole is a gap)
    ctx: list[MarketCtx] | None = None            # recorded ctx samples (parity), used instead of oi
    info: dict = ...                              # files, gaps, listing: copied into meta
def load_data(dir: Path, symbols, start: float, end: float, warmup_days: int) -> dict[str, BacktestData]
class Backtester:
    def __init__(self, pcfg: dict, data: dict[str, BacktestData], books: list[str] | None = None,
                 start: float | None = None, end: float | None = None, calendar: list[dict] | None = None,
                 check: bool = False, *, keep_decisions: bool = False)
    def run(self) -> BacktestResult
class LookAheadError(AssertionError)             # check=True: a decision read something from after its time
def parity(pcfg: dict, store_path: Path, start: float, end: float, out: Path | None = None, *,
           clock=time.time, calendar: list[dict] | None = None) -> dict   # replay recorded live data, diff the journal
def diff_journals(live, replay, step, untrusted=None) -> dict    # parity's diff, pure
def losers_by_exit(trades: Mapping[str, Sequence[ClosedTrade]]) -> dict   # how each book's losers ended
def format_losers(table: dict) -> str
@dataclass
class BacktestResult:
    trades: dict[str, list[ClosedTrade]]             # pieces, per book
    summary: dict[str, dict]                         # stats.summarize + slippage_stress, starting_equity, compare
    equity: dict[str, Sequence[tuple[float, float]]] # mark-to-market, 5-minute samples
    skips: dict[str, dict[str, int]]                 # per book: skip code -> count
    shadow: list[ShadowOutcome]
    attribution: dict
    meta: dict                                       # venue, coverage, readiness, settings, inputs lacking, events source
    decisions: list[Decision] = []                   # only with keep_decisions (parity)
    journal: object | None = None                    # only with journal=True: the streamed journal (6.22)
def write_report(result: BacktestResult, out: Path) -> list[Path]   # summary.json, report.md, equity.png
                                                                     # (+ journal.md with a journal)
```

- **Seeding without look-ahead**: the seam U is 00:00 UTC one day before the first replayed day. `seeds[tf]`
  holds only bars with `tf_end(t, tf) <= U`, for 5m, 15m, 30m, 1h, 4h and 1d from that timeframe's own
  files (there are no `1w` or `1M` keys: `seed("1d")` builds and closes them, 6.1); 10m =
  `resample(seeds["5m"], "10m", until=U)` (6.1: the last 10m period before U closes even when its last
  5m bar is missing). The Backtester asserts this and raises otherwise. Every bar after U comes from the 1m
  derivation chain. The seeded 5m bars feed the volume baseline in order (`rolling_volume`, as live,
  6.14). The 1m bars of `[U, start)` warm the BarStore and the volume baseline only: no fills, exits or
  decisions.
- **Where `load_data` finds the files**: under `dir`, at the relative paths `history.backtest_files(symbol,
  first replayed day, last day, warmup_days)` lists, which is the layout `history.download` writes (the site's
  own paths, `monthly/klines/BTCUSDT/1m/BTCUSDT-1m-2025-01.zip`, `daily/metrics/...`,
  `monthly/fundingRate/...`, each beside its `.sha256ok` marker). `start` is the first replayed time and `end`
  the end (exclusive), both rounded to whole minutes. A file whose marker matches its sha256 is verified; one
  without is used but never complete. Only files that can matter are looked at: seed timeframes before U,
  1m files from U, metrics from `U - 2 h`, every funding file (a missing unused file is no gap). A month whose
  listed daily files are not all there is read from its monthly file when that one is, and a missing monthly
  file from the daily files of that month that are, so a window shorter than the download finds its files.
  The seeds keep only bars that end by U; open interest is kept from `U - 2 h` (compact arrays) and funding
  up to `end`. A symbol with no 1m file at all is a ValueError.
- **Missing minutes**: a minute absent from a complete 1m file (monthly or daily: the file exists, was
  verified, and was read with no malformed row) had no trades on the venue: the backtester calls
  `BarStore.clear_gap` for it, as the live hub does after a REST backfill, in that minute's own turn of
  the replay, before the minute that follows it is processed (step 0 below). `iter_klines` yields bars
  only, with no counts (6.16), so the backtester finds missing minutes from the bar times and learns that
  a file was read whole from `read_klines([path])` on that file. A missing or failed file leaves a real
  gap (and entries blocked for 60 minutes), listed in `meta`, except before the listing: `history`
  guesses no listing date, so the files from before a symbol was listed (the leading run of missing
  files, 1d included) come back missing and mean "not listed yet", not a gap; the symbol's history
  starts at its first file that exists, and `meta` says so.
  As built: each 1m file is read once, whole, with `read_klines([path])`, whose counts say whether it was
  complete and whose bars are streamed (one file at a time per symbol, overlapping-free because the list
  comes from `kline_files`); a file with a malformed row, or that cannot be read, is not complete and is
  listed in `meta` as damaged. Before a symbol's first bar nothing is cleared (it was not listed yet);
  `meta.coverage[symbol]` gives `listed_from` (its first bar, when after U) and `not_listed_files` per kind. A
  minute is complete only while its file is, and a file is judged before any of its minutes is (the merge
  holds each symbol's next bar). Review fixes (revision 2.6): a symbol with any seeded bar was listed by the
  seam, so an absent 1m file of it from the seam on is missing (a gap listed in `meta`, its minutes counted
  as gap minutes), never "not listed yet", and no `listed_from` is claimed for it. **A position open across a
  real gap** (minutes of a missing, unverified or damaged file: nobody saw them, and its stop may have been
  hit in them) closes as the live engine closes a gap it can never backfill (6.14, 6.11b `risk_off`): when
  the symbol's next bar comes, before that bar, every book's position on the symbol opened before it closes
  `risk_off` at the worse of its stop and that bar's open, `meta={"gap_unreplayable": True}`
  (`meta.counts.gap_closes`); unknown minutes never let a position ride as if nothing happened. The
  Backtester refuses an `end` past any symbol's loaded data (ValueError): minutes that were never streamed
  would read, inside a complete file, as confirmed empty.
- **Replay**, minute by minute from `start`, the symbols merged by time (`heapq.merge`); for each minute T,
  per symbol in config order. Since revision 2.6 `timing.Sequencer` (6.11b) runs these steps and the
  backtester only feeds it: `begin_minute(T)` (steps 1 and 1b), each symbol's `bar_1m` (steps 2 to 4) or
  `empty` (step 0), `close_minute(T)` (step 5) and at the end `finish` (step 6); 6.11b gives the call
  sequence:
  0. A symbol without a bar at T in a complete file had no trades in that minute:
     `BarStore.clear_gap(symbol, T, T + 60)`; of steps 1 to 4 only 1b, which acts on whole books, runs
     for it. The 5m and 15m bars the clear closes are handled as in step 3; a decision bar it closes is
     decided in step 5, before the next minute's fills.
  1. Funding settlements with time <= T apply to positions opened before them (rate from the history,
     mark = the previous close), in every book and in the shadow run; all of a minute's settlements, for
     every symbol, come first in its turn, before any symbol's fill (revision 2.6, as live settles them when
     the hour begins).
  1b. Every book: `expire_pending(T)` (a retest limit whose `expires_at <= T` is journaled `expired` and
     never fills at T); then, while the event state as of T has `blackout` True (any source; a missing
     state counts as a blackout, as in 6.6), every book's `cancel_entries(T)`, so an entry queued before
     a window opened never fills inside it (6.11).
  2. Every book: `fill_pending(symbol, bar.o, T, bar=bar, in_event=...)`, with `in_event` from the event
     state as of T (6.11: it scales only a waiting close's slippage); the shadow run:
     `fill_pending(symbol, bar.o, T, bar=bar, in_event=...)` with the same `in_event`. The fills,
     Decisions and shadow outcomes these return are collected.
  3. `BarStore.on_bar_1m(bar)`; each closed 5m bar adds its `rolling_volume` sample to the volume
     baseline; each closed 15m bar runs every book's `rearm`.
  4. The event state for this bar is `EventCalendar.state(T + 60, None)` (the file, else fixed windows:
     the backtest has no live calendar); `xin = exit_inputs(bars, symbol, event, pcfg=pcfg)` with it
     (event fields only from the file, 6.6) and `in_event` likewise (6.11); every book: `on_bar_1m(symbol,
     bar, xin, in_event)`; the shadow run likewise (its outcomes collected, as from its `settle_funding`
     and `on_late_bar`).
  5. After every symbol of minute T, when `now = T + 60` is a decision boundary (`tf_end` of the decision
     bars that just closed; the live engine decides as of the same `now`, 6.21): every book's
     `expire_pending(now)` first, so a retest that expires exactly at the boundary lapses before the
     batch, as live; then the boundary's batch, for each symbol whose decision bar a bar closed:
     `snapshot_inputs` (the backtest InputState of 6.6 rule 7) -> `build_snapshot` -> `Strategy.evaluate`
     (the Strategy built with `pcfg["decision_tf"]` and `tz`, 6.7), then `decide_all` and
     `ShadowBook.consider`; then each symbol whose decision bar a clear closed (step 0) in a batch of its
     own, as of the same `now`, as live decides it after the hub's backfill (6.21); then every book
     journals `note_skip(symbol, now, "replayed", "decision bar too old: no entries")` for each symbol
     whose decision bar has still not closed (a minute lost with a missing or failed file), as live does
     for a symbol still waiting `decision_max_delay_s` after the boundary. Decisions are made only at
     boundaries, and all of them before the fills of minute `now`.
  6. At the end, every book closes each open position with `Book.close(symbol, last close, its time,
     "end_of_data")` (6.11); open shadow trades are dropped.
- **Requirements for the backtester (revision 2.5), met by `backtest.py` (revision 2.6).** It drives
  `timing.Sequencer` (6.11b) exactly as 6.11b's "How the backtester drives it" says, so requirements 1 and 2
  are the Sequencer's and are met; requirement 3 is no longer needed once the engine drives the Sequencer too
  (every batch reads its inputs as of the boundary):
  1. met: `expire_pending` and, in blackout minutes, `cancel_entries` before the minute's fills; `in_event` to
     every `fill_pending` (the ShadowBook's included) and every `on_bar_1m`; every Report entry collected
     (fills, closes, decisions, shadow outcomes, funding and late-bar results); every open position closed
     with `Book.close(..., "end_of_data")` at the end (`Sequencer.finish`). An event cancel frees the trigger
     id (6.11), so the same setup may be queued again once the window is over, in both paths;
  2. met: a symbol whose decision bar a clear closed (step 0) is decided in its own batch right after the
     boundary's batch, against the book state as of the boundary;
  3. not needed (above): `parity()` normalizes a late batch's membership instead (difference 5 below).
- **As built, the driver's own steps**: settlements by the seam set `InputState.settled` (the known rate at
  the first decision); later ones are handed to `Sequencer.funding` before their minute, at the previous 1m
  close, and a symbol without a close yet only sets the known rate. The ctx sample of 6.6 rule 6 is appended
  at every boundary from `start - 2 h` on, with the newest open interest whose `known_at <= now` and no older
  than 900 s (older is unknown, never "unchanged"); `InputState.ctx` keeps 2 h of them. Equity is sampled
  every 5 minutes after `close_minute` (`broker.equity` at each symbol's last 1m close; a sample whose open
  position has no mark at most 900 s old is skipped) and once more at `end` after the end-of-data closes.
  `summary[book]` is `stats.summarize(trades, starting_equity, timezone, equity_series=equity)` plus
  `slippage_stress` (net at 1.5x and 2x), `starting_equity` and, with base among the books, `compare`
  against base at the `1 - 0.05 / k` level (section 7). Books run store-less; the Books' clock reads the
  replay time.
- **No-look-ahead check** (in tests, and with `check=True`): at every decision, every bar it reads has
  `tf_end <= now` (`closed(..., until=now)` and the features cut make this hold even when the store
  already holds later bars, 6.1, 6.6); the OI used has `known_at <= now`; the funding rate used has a
  settlement time <= now.
  As built, after each batch: no bar of any timeframe in the store ends after `now` and no 1m bar is forming,
  the snapshot was taken at `now`, the ctx sample is stamped by `now`, the open interest it carries was known
  by `now`, and `funding_settled` was settled by `now`; a failure raises `LookAheadError`.
  `meta["check"]` counts the decisions checked.
- **Streaming and memory**: nothing larger than the bounded BarStore is kept; target RSS <= 150 MB for a
  year of three symbols. Indicators are computed once per (symbol, tf, bar close) and shared.
  As built: the 1m bars of the three symbols are merged with `heapq.merge`, one file per symbol in memory
  at a time; open interest and the equity samples sit in float arrays (a year of 5-minute rows is about
  1.7 MB a series); Report entries are dropped once counted, so only the closed pieces, the shadow
  outcomes and (with `keep_decisions`) the decisions grow with the run. Shadow outcomes are slimmed as they
  come: their features keep what the attribution and the reports read (bias, coverage, regime, level,
  level_kind, target_kind, volume_z, oi_change_1h, funding_8h, stop_pct and any stop_pct_<basis>, the news
  and Fed keys, and only the base plan in `features["books"]`); every book's verdict stays. Measured on
  synthetic 1m files for BTC, ETH and SOL: `load_data` plus the merged stream of a year's 1.58 million bars
  peaks at about 122 MB RSS in 9 s; three replayed days with every book and `check=True` peak at 131 MB and
  take about 16 s a day (22 ms per snapshot and 1.5 ms per 1m bar's exit inputs, which recompute their
  indicators per call, 6.6), so a year is a run of one and a half to two hours. A slimmed shadow outcome is
  about 2 KB; a year of a market that sets up every few minutes holds enough of them to pass 150 MB.
- **Where it runs**: off the VM. The CLI refuses when `MemTotal < backtest.min_mem_gib` unless `--force`,
  and then runs at `nice 19`. It never runs inside the perps service container.
- `meta` lists the venue, the bars and indicators each symbol had at the first decision, OI and funding
  coverage (each coverage segment reported separately), readiness at the start, the event source (`file`
  or `fixed_windows`) and the number of events covered, the gaps left by missing files, and the inputs
  the backtest lacks compared with live (news, book, liquidations, Polymarket).
- **The explained journal** (6.22): `Backtester(..., journal=True)` (the CLI always passes it) feeds every
  Report entry to a `journal.Journal` over the run's books and streams the Notes, as they come, to an unnamed
  temporary file (`journal.StreamWriter`, skip lines and roll-ups stop at 64 MB, everything at 128 MB), so a
  year of 17 books never sits in memory; `BacktestResult.journal` holds that file and `write_report` copies
  it to `journal.md`, adding the run's skip totals by code. The journal only reads the books' objects: a run
  with it and one without give identical trades, skips and summaries (tested).
- `write_report`: `report.md` opens with the period, the venue and the events line: "events: file
  us_events.csv (N events)" or "events: fixed windows (entries only), event exits off: no calendar". Every
  book shows R first (expectancy R with its interval, then dollars), its verdict, `viable`, the symbol
  concentration, and the net at 1.5x and 2x the modelled slippage (`stats.slippage_stress`, 6.13), so a
  result that only survives the assumed costs is visible as such. Then the filter attribution and the
  book comparisons (6.13).
  As built: `report.md` then lists each symbol's 1m bars, confirmed empty minutes, gap minutes, the start of
  its history when earlier files were not listed yet, and the missing or damaged files by name; each book's
  block gives R with its interval, dollars, the verdict with positions and losses, `viable` with gross and
  cost bps, the concentration, net at 1x, 1.5x and 2x slippage, the drawdown, the top skip codes and the
  comparison with base; then "How the losers ended" (`format_losers`: per book and per symbol, losers that
  hit their stop, any of `STOP_REASONS`, that were liquidated, and that closed another way, by reason);
  then the shadow attribution tables ("too early to rank filters" below 100 removed setups with 30 losses).
  `summary.json` holds the meta, each book's summary, skips and last equity, the attribution and the
  losers table (non-finite numbers as null). `equity.png` is `charts.equity_chart` of every book's samples,
  left out of the returned paths when matplotlib cannot draw it. Every file is written atomically.
- `parity`: replays the recorded live 1m bars, ctx samples and settlements of `data/perps.sqlite` (opened
  read-only and copied first) through the Backtester and diffs its decisions against the live journal by
  `(book, trigger_id, action)`. It seeds from `store.bars(src=venue)` with the same seam rule as live
  (on a Hyperliquid store those bars come from REST seeds of at most 5000 bars per interval, 6.14, plus
  the bars saved live, so its volume baseline can start with fewer samples than a Binance backtest's);
  when the stored bars cannot make every timeframe ready at the seam, it returns `{"status":
  "insufficient_seeds", "missing": [...]}` instead of a misleading agreement rate. Both paths decide as
  of the boundary (`now = tf_end` of the decision bar, 6.21) and read history through `closed(...,
  until=)` (6.1), so a replay recomputes each decision from what was known then. Target: 100% agreement
  once `parity()` has normalized the differences inherent to the two paths, each listed in its result
  with its count:
  1. **Retest fills**: live fills a retest limit on the first trade through it, the backtest on the bar
     that trades through it (at the limit, or at the open when the bar opened through it), so the fill
     price and time of a retest entry are not compared; its decision, and whether it filled, are.
  2. **Entry fills one trade apart when a boundary closed late**: a decision bar whose last minute had
     no trades is decided live in a late batch, after the hub's backfill, and fills at the next trade
     after it; in the backtest it is decided at the boundary (step 5) and fills at the next minute's
     open, so such a fill may differ by one trade in time and price.
  3. **Untrusted bars**: a bar the broker cannot trust (6.10) is skipped by both paths, but live checked
     that minute's trades as they came, so an exit inside such a minute may come at another time and
     price.
  4. **Live-only inputs**: news, the order book, liquidations and Polymarket exist only live (`meta`
     lists them); a decision that differs only where one of them entered it is reported apart, not
     counted as a disagreement.
  5. **Late-batch membership after an outage** (revision 2.6): a stream outage that turns a bar-closed
     symbol into a late batch live changes which symbols share a batch (and so `decide_all`'s ranking), or
     leaves a symbol journaled `replayed` that the backtest decided.

  As built (`diff_journals`, pure): decisions without a trigger id are not compared. Rows are paired per
  `(book, trigger_id, action)` in time order, a pair only when its two rows are at most `window_s` apart
  (parity passes the longest `retest_minutes` of the books plus 120 s; default 30 minutes plus 120 s): a
  trigger id names a level and comes back after a rearm, so rows farther apart are different decisions and
  each is compared on its own (revision 2.6 review fix); a pair agrees, and a paired entry whose fill
  minute differs counts as difference 1 when either plan is a maker (retest) fill, else as difference 2
  within 120 s, else as a disagreement. An unpaired row is put down to difference 5 when the live journal
  holds a `replayed` note at its boundary (for that book; a replay-only row, any book), to difference 4 when
  the live side (the other side's rows of that trigger count only within `window_s` of the row) carries a
  `security`, `cascade` or `event` code or blocker (the live calendar, the news and the
  liquidation feed), or when a known live spread entered a plan code (`stop band leverage cost loss_cap
  notional room moved margin`, or an entry) on both sides, to difference 3 within 12 h after a stored 1m
  bar the broker would not trust on that symbol, and otherwise counts as a disagreement. `agreement` =
  agreed / (agreed + disagreements). Live decisions are compared from the first boundary the replay decides
  (`next_boundary(start)`), and both journals over the same window `[next_boundary(start), end)`: the
  replay's decisions at a boundary equal to `end` (whose entries could never fill) have no live row to
  meet. The store is copied with SQLite's backup API through a read-only connection (immutable when no log
  lies beside it) and the copy opened read-only; the venue is the most common `src`
  of the stored 1m bars in the window; seeds come from `store.bars(symbol, tf, src=venue)` (intraday from
  `backtest.warmup_days` before the seam, 1d from 1700 days); a stored minute without a bar counts as
  confirmed empty (counted in `empty_minutes`); the recorded ctx samples are replayed as they were stamped
  and the stored settlements as funding; the calendar is `calendar` or the `events.file` path. The seam
  check runs `readiness(now=U)` on the seeded store and names the timeframes behind each unmet item (the
  24h VWAP and taker flow are built by the warm-up and do not count; the volume baseline counts as 5m), or
  `["1m"]` when the window has no stored 1m bar. The result: `status` ("ok", or "no_decisions" with
  `agreement` None when nothing was compared), `ts` (from `clock`), `agreement`, `start`, `end`, `seam`,
  `venue`, `compared`, `agreed`, `disagreements`, `differences` (the five counts), the first 50
  `mismatches`, `live_decisions`, `replay_decisions`, `empty_minutes`, `untrusted_bars`,
  `positions_open_at_start` (per book: the replay starts flat, so these explain early disagreements) and
  `events`.

  With `out` (the CLI passes `data/perps-parity.json`), it writes the result atomically (a temporary
  file in the same directory, then `os.replace`). The desk shows the last agreement rate from that
  file.

### 6.19 ctmc/alerts.py

```python
def fetch_movers(client: httpx.Client, watchlist: dict[str, str]) -> list[dict]
def mover_alerts(movers: list[dict], perps_market: dict[str, dict], state: dict, now: float,
                 acfg: dict) -> tuple[list[str], dict]                       # pure: alert texts, new state
def trade_alert(kind: str, book: str, item: Position | ClosedTrade, *,
                explain: str | None = None) -> str                          # "open" | "close"
def deliver_text(text: str, client: httpx.Client, env=os.environ) -> bool
_sleep = time.sleep      # the one retry_after wait in deliver_text; tests replace this module attribute
```

- `fetch_movers`: one streamed GET `https://api.dexscreener.com/token-pairs/v1/solana/{mint}` per mint,
  for at most 30 mints a round in watchlist order (no redirects, a 15 s timeout per read, the body capped
  at 4 MB; the answer is a list or `{"pairs": [...]}`). The batch `tokens/v1` endpoint is not used: it
  returns one pool per mint by DexScreener's own ranking, not by depth (on 2026-12-18 WIF's was an $82k
  pool beside its $3.2M one). A call that fails the way every call would (no answer, HTTP 403, 418, 429 or
  451, a redirect) ends the round, and the mints not asked yet stay unknown; an error of one call alone (a
  5xx, a 404, an unreadable body) does not stop the others. A mint listed under two symbols is asked once;
  a value that is not a base58 Solana address never goes into a URL. For each watchlist symbol keep the
  pool whose `baseToken.address` is that mint (a pool holding it as the quote token never counts: its
  `priceUsd` is the other token's) on chain `solana` (a pool naming another chain is skipped): known
  liquidity first, then the highest `liquidity.usd`, and only on equal liquidity a usable price; a full
  tie keeps the first seen. A broken price on the deepest pool leaves the price unknown rather than
  handing the row to a thin pool. It returns one row per symbol, in watchlist order: `{"symbol", "mint",
  "price", "h1", "h24", "liquidity_usd", "url"}` with `h1`/`h24` in **percent** from `priceChange`;
  `symbol` is the watchlist key without control characters (at most 64 characters). A symbol without a
  pair, a failed call or an implausible value (a price outside (0, 1e12], a change outside [-100, 1e7] %,
  liquidity outside [0, 1e13], a url not under `https://dexscreener.com/`) yields None (never 0). It never
  raises, and it blocks: a caller with an event loop runs it in a worker thread.
- `mover_alerts` (pure: no clock, no I/O, the inputs are never changed): `acfg` is laid over the `alerts`
  defaults; an unusable value falls back to its default, `max_per_hour` is clamped to 1..1000, and only
  `enabled: false` disables. A meme alerts when `|h1| >= meme_h1_pct` or `|h24| >= meme_h24_pct`; BTC, ETH
  or SOL when `|chg_1h| * 100 >= perps_h1_pct` (`perps_health.market` values are fractions: one outside
  (-1, +1] is bad data and ignored, and other keys of `perps_market` are ignored). Thresholds are inclusive
  (with a 1e-9 relative tolerance). Candidates go strongest first (move divided by threshold), at most one
  per symbol per call. Dedupe key `SYMBOL:up|down`, shared by meme and perps symbols of the same name; a key
  alerts again once `cooldown_h` has passed since its last alert. At most `max_per_hour` alerts go out in
  any rolling 3600 s (`state["sent"]`); a candidate held back by the cap is not recorded, so it can go out
  at a later call. The cap covers mover alerts only: `trade_alert` keeps no state.
- Text: `🚀 FARTCOIN +10.4% in 1h · $1.23 · 24h +18.0% · not held` (🔻 for a fall). When both windows pass,
  the 1h move leads. Meme prices: 2 decimals from $1, four significant digits below (`$0.0003989`),
  scientific notation below 1e-8; perps prices use the desk's decimals; an unknown price prints `price
  n/a` and the alert still goes out. The text ends `· held` only when the caller marked the row (a mover
  row, or `perps_market[symbol]`) with `"held": True` or a positive count of open positions; anything else
  ends `· not held`. The mark never changes whether an alert goes out.
- `state` is `{"v": 1, "last": {key: epoch}, "sent": [epoch, ...]}`, plain JSON kept in kv (`alert_state`).
  Every call checks and prunes it: it drops values that are not finite numbers, times more than 60 s in the
  future, keys over 80 characters, expired keys and sends older than an hour, and keeps at most 512 keys
  and 1,000 sends; a malformed state reads as empty. A non-finite `now` gives no alerts and the checked
  state, unpruned; `enabled: false` gives no alerts and the pruned state.
- `trade_alert`: an open, from the Position: `🟢 LONG SOL 10x · base · entry 187.42 · stop 184.90 (-$9.80) ·
  liq 170.10` (🔴 for a short). A close, from the combined ClosedTrade row (piece 0): `✅ CLOSED SOL long
  +$18.40 (+1.9R) · trailing stop · held 2h10m`; a book other than `base` is named, `✅ CLOSED SOL long ·
  ride · +$18.40 (+1.9R) · trailing stop · held 2h10m`, so a second book's closes are never taken for the
  main book's; a book with a title in `models.BOOK_TITLES` goes by it, `🟢 LONG SOL 2x · Long holds · ...`. A row with `partial` true reads `✂️ PARTIAL`, never `CLOSED`. The icon follows
  `ClosedTrade.outcome`: ⚪ scratch, ✅ win, ❌ loss. Exit words: `stop_initial` stop loss, `stop_breakeven`
  breakeven stop, `stop_trail` trailing stop, `trend_flip` trend-flip stop, `take_profit` take profit,
  `partial` partial target, `time` time stop, `event` flattened before news, `liquidation` liquidated,
  `manual` manual close, `risk_off` risk-off close, `end_of_data` end of data; an unknown code is cleaned
  and escaped. Hold: `45s`, `35m`, `2h10m`, and from three days on `45d 7h`. Fields are read defensively (a broken value prints n/a); only a
  kind other than "open" or "close" raises ValueError. HTML-escaped. `explain` (keyword-only; the journal's
  short explanation of that open or close, 6.22) follows the line on its own lines, each cleaned of control
  characters and HTML-escaped, the whole cut with an ellipsis so the message stays under 4096 characters;
  None or blank adds nothing, so `trade_alert(kind, book, item)` is the bare line.
- The "follow the buyers" account has texts of its own, each headed `Follow the buyers`: `flow_trades` (one message a
  day: new longs, new shorts, closed with what each made, cut back, then how many of each side are held and the
  account's worth; `nothing to change today` when so), `flow_cut` (a squeezed short cut back), `flow_closed`
  (shorts whose profit is taken, one message a minute for all of them; liquidated; a delisted coin; or no new ranking
  for days), `flow_late` (Binance's numbers are late) and `flow_unread` (a first start still without numbers after two
  hours, with the last error).
- `deliver_text`: the same owner-only checks as the desk: the token looks like `digits:chars`,
  `TELEGRAM_OWNER_ID` is positive ASCII digits equal to `TELEGRAM_CHAT_ID`, the text is not blank and at
  most 4096 characters, and `getChat` says the chat is private and has that id. One `sendMessage`
  (`parse_mode=HTML`, `disable_web_page_preview`), confirmed only when `result.chat.id` is the owner's.
  One honoured `retry_after` per message (the JSON `parameters` first, then the `Retry-After` header, at
  most 30 s), shared by both calls and waited through `_sleep`. Replies are capped at 1 MB, with no
  redirects. Returns False on failure (logged without the token or the URL, never raised, never retried in
  a loop).
- Importing the module installs, once per process, a filter on the `httpx` logger that masks
  `api.telegram.org/bot<token>` in its request lines.
- No matplotlib and no meme imports in this module.

### 6.20 ctmc/desk.py and ctmc/checkin.py — the desk report

```python
@dataclass
class DeskReport:
    parts: list[str]         # Telegram HTML messages in order, each <= 4000 characters
    caption: str             # HTML caption for the chart, <= 1000 characters
    chart: bytes | None
    plain: str               # tag-free preview
    healthy: bool            # meme runner heartbeat fresh: paper true, rounded age 0..45 s (unchanged meaning)
    perps_healthy: bool      # perps_health.paper is true and 0 <= now - ts <= 45
    complete: bool           # the separate Jupiter study finished (unchanged meaning)
def build(root: Path, now: float, cfg: dict, *, movers: list[dict] | None = None, vm: dict | None = None) -> DeskReport
def deliver(report: DeskReport, client: httpx.Client, env=os.environ) -> bool
def vm_stats(root: Path) -> dict          # /proc load, memory, uptime; disk of the data volume
_PROC = Path("/proc")    # where vm_stats reads; tests point it at a fake root
_sleep = time.sleep      # deliver's 1.1 s spacing and its retry_after wait; tests replace it
```

- `build` reads local files only, under `root`: `perps.sqlite` (read-only), `perps-intel.sqlite`
  (read-only, and only when it exists), `perps-parity.json`, `paper.sqlite`, `paper-candidates.sqlite` and
  `jupiter-study.sqlite`. It never uses the network: `checkin.py` calls `alerts.fetch_movers` with its own
  client and passes the movers in. It never raises. Every part, and every block inside a part, is guarded:
  a failure renders `<name> unavailable: <reason>` (the reason cleaned, the data folder's path removed, the
  token masked) and the rest still sends; a failure outside the parts gives a one-part report, `CTMC Desk ·
  Paper` and `Report unavailable: <reason>`. The flags come from a context read once, so a failing part
  cannot change them. `build` takes no title: `checkin.py` adds one (below).
- Bad perps settings or an unreadable database render `Perps unavailable: <reason>`; without a database,
  `Perps unavailable: there is no perps database yet (the engine creates it on its first start)`. `perps:
  false` and `enabled: false` are the same after `perps_config` (the defaults with `enabled: false`): the
  Perps part says `Perps disabled in config.yaml: no paper trading and no chart.`, there is no chart, and
  the Market part says `No market snapshot: perps are disabled in config.yaml.`
- Chart: section 6.17, drawn only when `report.chart` is true, from `store.bars(chart_tf)` (the engine
  saves every closed bar), with `hours = report.chart_hours`, the `base` book's stored pieces and open
  positions, the bars since `now - 3600 x chart_hours - 250 x TF_SECONDS[chart_tf]`, and what every reported
  account made over the last 7 days (6.17 says what changes while base is left out of `open_books`). Without a
  picture, the Perps part ends with an italic note such as
  `Chart unavailable: nothing to draw yet, or matplotlib is missing.`
- Caption: `<b>CTMC Desk · Paper</b> · Fri Dec 18 10:00 PST`, the last heartbeat's prices (`BTC 98,530 ·
  ETH 3,372.00 · SOL 195.62`), what the running setup has made (`Setup <name> · all books so far +$70.00 · today
  +$50.00 · 1 of 2 days up`; while that is unknown, `Base equity $1,012.40 · today +$12.40`), and `<i>15m candles,
  last 24h · base entries and exits · 7-day profit by book</i>`; lines are dropped from the end until it fits 1000
  characters. A window of two or more whole days is written in days. While base is left out of `open_books`, the
  last line names the long-hold entries and exits.
- A watchlist coin is a **mover** when `|h1| >= report.mover_h1_pct` or `|h24| >= report.mover_h24_pct`
  (percent, inclusive).
- Message layout. Each part starts a new message. Blocks inside a part are separated by a blank line and
  packed to at most 3,900 characters (room for the chart note); a block too long for one message is split
  between lines, and a `<pre>` table cut in two is closed and reopened. Tables are in `<pre>`, ASCII, at
  most 32 characters wide (cut before escaping) so a phone does not wrap them. In order:
  1. **Header**, on top of the first part: `CTMC Desk · Paper` and `Fri Dec 18 · 10:00 PST`.
  2. **📈 Perps**:
     - Books, R first: a table `Book Pos Avg R Net` (positions, expectancy in R, net dollars) with a
       `95% a to b` row under each book that has an interval; books without a close are counted, `N more
       books without a close yet`. Until a book is judged (section 7) the block ends `Too early to tell:
       base has N of 100 positions and M of 30 losses.`, and then `Best book: <name> <R> (95% a to b) on N
       positions`.
     - Base book: equity (the heartbeat's when fresh, else a stored sample at most 15 minutes old) and
       realized P&L, today and 7 days, fees and funding paid or received over 7 days, open risk and the
       number open, and `⏸ <RiskGate.status>` when entries are paused. The desk works that status out
       itself from stored rows (open positions, finished positions, day net, open risk) with the base
       book's risk settings, falling back to `perps_health.books.base.paused`.
     - Open positions (base, at most 6), each as `🟢 SOL long 10x · open 2h10m · since 07:00`, then `Entry
       187.42 · mark 189.10`, `uPnL +$8.96 · +0.9R` and `Stop 184.90 trailing · liq 170.10`; then `Other
       books: 3 open (ride 2, quick 1)`. The mark is the heartbeat's price when fresh, else a stored ctx
       mark at most 2 minutes old, else the latest stored 1m close of the last 3 minutes, else n/a (and
       uPnL n/a).
     - Closed last hour (base, finished positions, newest first, at most 8): `✅ SOL long +$18.40 · +1.9R`,
       then `   trailing stop · held 2h10m` (❌ loss, ➖ scratch, 💥 liquidation).
     - Exits by reason (base, all time): losses, wins and scratches by cause, one count per finished
       position: `Losses: 3 stopped out · 1 time stop · 1 liquidated`, `Wins: 1 trailing stop · 1 target`,
       and `Scratches: 1 breakeven stop` when there are any. A loss by any code in `STOP_REASONS` (the
       initial, breakeven and trailing stops and the trend flip) counts as `stopped out`. A liquidation is
       always counted on its own, even at 0 (`Losses: none · 0 liquidated`). The other causes read initial
       stop, breakeven stop, trailing stop, trend flip, target, partial target, time stop, event exit,
       manual, risk-off and end of data, in `EXIT_REASONS` order. Then a table `Exit N Avg R Net` from
       `summarize()["by_reason"]`, which counts the pieces of finished positions (a partial target and the
       final exit of one position are two rows). A position still open after a partial is in neither yet.
     - Best skip this hour: the highest-scoring base skip of the last hour (the codes `used`, `replayed`
       and `shutdown` are bookkeeping and ignored), `SOL long · score 68 · funding crowded · 09:41`; else
       `perps_health.best_skip_1h`; else `No skipped setups this hour.`
     - Filters (shadow run): `Best filter` (the lowest `removed_mean_r`) and `Worst filter` (the highest),
       each with the number removed and the mean R, only for filters with at least 100 removed setups
       including 30 losses (6.13); with one such filter, `Only ranked filter`; else `Too early to rank
       filters: <code> has N of 100 removed and M of 30 losses.` or `Too early to rank filters: no shadow
       results yet.`
  3. **🌐 Market**, from `perps_health.market`: three tables (price, 1h and 24h change; trend arrows `1w
     1d 4h 1h 15m` (unknown `·`) and regime; funding per 8h, OI change 1h, buyer share). When the heartbeat
     is stale the tables keep its last values under `Snapshot 2h 0m old · engine offline or stale`. Then
     the liquidations of the last hour per symbol, or `Liquidations: n/a (price-shock guard only)`; the
     next high-impact event in three lines (label and source, title, `Thu Dec 17 05:30 PST · in 19h 30m`)
     from the intel file, else `perps_health.intel.next_event`, else the `events.file` calendar. A fresh
     calendar with nothing high-impact ahead says how far it reaches (revision 2.5): `Nothing high-impact`
     and `before Mon Dec 21 21:00 PST` on two lines when `calendar_until()` (6.15) is within 7 days, else
     `Nothing high-impact in the next 7 days`; once its covered days are over and neither other source has
     an event, `New week's calendar not published yet`. Then the newest headline (assets and age, then the
     title); up to three Polymarket lines. Each falls back to `n/a`.
  4. **🐸 Memes**: the watchlist (`Watchlist · 2 movers` or `Watchlist · no movers`; movers first with 🚀
     or 🔻, quiet coins with ▫️, at most 12 lines; rows matched to `report.meme_watchlist` by mint, then by
     symbol; `Watchlist prices n/a: WIF, FARTCOIN` when no rows were passed), candidates and the top skip
     reasons, the paper meme runner (entries, cash, open positions and the last hour: the old check-in
     lines, compacted), and the separate Jupiter study.
  5. **🩺 Health** (last):
     - Heartbeats: `Perps engine · running · beat 4s ago · up 3d 20h`, or `OFFLINE or stale · last beat 2h
       0m ago`, `disabled in config.yaml`, `says it is disabled (restart it after enabling perps)`, why
       there is none, or why it cannot be trusted (`heartbeat in the future: check the clock`, `heartbeat
       not marked paper: check the engine`); the meme runner likewise, with its leader-quote ages.
     - Engine, whenever a heartbeat exists (a stale one shows its last values): `Bar venue hyperliquid ·
       clock skew 0.3s` (the largest `|skew_s|`), `Ready · BTC ✓ · SOL waiting: 1w trend 98/105 bars`
       (up to four readiness items, each cut to 32 characters), `Errors 1h 0 · loop lag 12 ms · decisions
       1h 12` and `Engine CPU 3.1% · RSS 142 MB`.
     - Feeds: `Feeds · all 14 ok` or `Feeds · 3 of 14 down`, then one line per source, sources with a
       problem first, without a table. Down feeds are grouped by reason and age, `binance ✗ candles, liq
       down 6h · blocked in this region (HTTP 451)` (the reason cut at a word to 60 characters); the
       source's working feeds follow on one ✓ line, and a source whose feeds all work is a single line,
       `hyperliquid ✓ candles · trades BTC ETH SOL · ctx · book · funding`. Trades are named per symbol
       from `FeedStatus.symbol`, `liquidations` is shortened to `liq`, and a kind equal to its source's
       name is left out (`polymarket ✓`). Rows come from `perps_health.feeds`, else from
       `store.feed_statuses()` plus the intel monitors' `status()`. When the heartbeat is stale the title
       adds `as of the last beat, 2h 0m ago`, ages count on to now, and each ✓ line ends with its oldest
       age, `· 2h old`.
     - VM: load and CPUs, memory and swap, the data volume's disk, uptime (`vm_stats`, or `vm` when given).
     - `Version <CTMC_VERSION> · engine <perps_health.version> · restarts 24h: N`; the engine's version
       shows only when it differs. A restart is a start in kv `perps_starts` within the last 24 hours with
       an earlier start on record: while fewer than 50 starts are kept, the oldest is the first start ever
       and does not count.
     - `Parity 98.2% · Thu Dec 17 13:00 PST` from `perps-parity.json` (`agreement`, 0..1, and `ts`), or
       from `perps_health.parity` when that file does not exist; `Parity n/a · not run yet`, `Parity n/a ·
       not enough stored bars yet (1w)` for `{"status": "insufficient_seeds", "missing": [...]}`, `Parity
       n/a · unreadable result file`, or `Parity n/a · unknown result format`.
     - `No real orders · paper only`, added outside the guarded part so it always shows.
- Every dynamic string is cleaned and HTML-escaped. Unknown values print `n/a`. Prices go through
  `charts.price_label` (thousands separators; BTC 0 decimals, ETH and SOL 2). Results are signed money
  (`+$18.40`); table money is whole dollars, or K/M when it would not fit; R has one decimal; fractions
  from health print as percents.
- Times are in `timezone` (Pacific). One date style everywhere, the chart's included: `Fri Dec 18 10:00
  PST`. A time inside a line is `07:00` today, `Thu 14:00` within 6 days, `Thu Dec 10 14:00` before that.
  How long a position is or was open: `45s`, `35m`, `2h10m`, `52h05m` (under three days it stays in hours),
  then `8d 0h`, as in the trade alerts. Ages and spans of the system (beats, uptime, countdowns): `4s`, `12m`, `2h 10m`, `3d
  20h`.
- `deliver`: owner-only: `TELEGRAM_BOT_TOKEN` not empty and free of `/?#% `, `TELEGRAM_OWNER_ID` ASCII
  digits equal to `TELEGRAM_CHAT_ID`, and `getChat` says the chat is private and has that id. Then the
  chart with `sendPhoto` (multipart, the caption cut by whole lines to 1000 characters, `parse_mode=HTML`),
  then each part with `sendMessage` (`parse_mode=HTML`, `disable_web_page_preview`), 1.1 s apart, honouring
  one `retry_after` (at most 30 s) per message. If the chart is not confirmed, the text still goes out with
  `Chart unavailable: Telegram did not take the picture.` added to the first part (or sent first, on its
  own, when it does not fit). A message counts only when `result.chat.id` is the owner's; every part is
  tried, and `deliver` returns True only when every part is confirmed. Failures are logged without the
  token, never raised; a filter on the `httpx` logger masks the token in its request lines.
- `checkin.py` keeps its CLI (`--send`, `--startup`), the names `message()` and `deliver()` used by
  existing tests, and duplicate suppression, now keyed on `(healthy, perps_healthy, complete)`. Every run
  prints the plain text.
  - `--startup` builds the same report and adds `· Startup` to the title in the first part, the caption
    and the plain text: `CTMC Desk · Paper · Startup`. The hourly report has no label.
  - `message(root, now, title)` still returns `(plain, healthy, complete)`; `perps_healthy` is only on the
    DeskReport.
  - `deliver(text, client, env=os.environ) -> None` takes a DeskReport or plain text (escaped and split at
    line ends into parts of at most 3,900 characters) and sends it through `desk.deliver`. It raises
    `ValueError("owner not configured")` before touching the client, `ValueError("nothing to send")`, and
    `ValueError("delivery unconfirmed")` when any part is not confirmed.
  - `--send` skips a report whose flags equal those of the last row sent less than 45 minutes ago (it
    prints `Duplicate suppressed`). `data/checkins.sqlite` is opened with a 90 s lock wait and `BEGIN
    IMMEDIATE`, so a second sender waits for the first and then sees its row; after 90 s it exits with
    `Check-in state unavailable: another check-in is still sending (no answer within 90 s)`. On open it runs
    `PRAGMA table_info(sent)` and, if `perps_healthy` is missing, `ALTER TABLE sent ADD COLUMN
    perps_healthy INTEGER` (old rows read NULL, so the first new report is never suppressed; a second run
    adding the column first is tolerated); a test starts from the 3-column file the VM already has. A
    failed delivery exits with `Telegram delivery failed: <reason>` and records nothing, so the next run
    sends every part again.
  - With a watchlist, `ctmc.alerts` is imported lazily and `fetch_movers` is called with the check-in's own
    client (12 s timeout, no redirects); any failure gives no movers, and the report says `Watchlist
    prices n/a`.
  - `.env` is loaded through `ctmc.env._load_dotenv`, falling back to `ctmc.__main__._load_dotenv` until
    Phase 4 adds `ctmc/env.py`.
  - `--preview DIR` writes `desk.png` (removing an old one when there is no chart), `desk.html` (a
    phone-width page that looks like the messages; the newline after each `</pre>` is dropped there only,
    since Telegram needs it) and `desk.txt`.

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

**As built** (`engine.py`, revision 2.6; where this section and the code disagree, the code wins): the
constructor refuses anything but paper (`ValueError` "perps runs on paper only" for a `mode` other than
`paper`, `paper: false`, `live` or the environment's `CTMC_PERPS_LIVE`) and binds itself to the hub; `env`
gives `CTMC_VERSION` (health `version`) and the Telegram owner settings (`TELEGRAM_BOT_TOKEN`,
`TELEGRAM_OWNER_ID`, `TELEGRAM_CHAT_ID`): alerts run only when `alerts.enabled`, `notify` is given and all
three are set. `run()` installs the SIGINT and SIGTERM handlers (`stop()`), awaits `start(clock())`, starts
`hub.run(symbols)` and the `run()` of a news or Polymarket monitor that has an HTTP client, then calls
`step(clock())` once a second, measuring the loop lag, and ends with `shutdown()`. A `StoreError` from
`start` is logged and raised, so the caller stops with its message. Everything a sink method does is inline
and synchronous; a venue switch, which must await REST, runs in the next `step`. Writes are queued and
flushed by `step` each second: the closed bars (one `save_bars` per symbol and timeframe), then
`perps_last_bar` in its own transaction, then the explained journal's lines of that second (6.22: the
Sequencer's sink hands every entry to `journal.Journal` the moment it happens, and the flush appends the
finished Notes to `data/perps-journal/`; a journal failure is counted in the errors and never stops the desk). Only a symbol some book holds is replayed bar by bar after
`perps_last_bar`: for one no book holds, the replay's last processed bar is the minute before the start
(the BarStore and baselines still take every bar), since nothing waits there after a restart; so a 15m bar
of the downtime re-arms no trigger id (an id then frees by its TTL). The module attribute
`engine._to_thread` (normally `asyncio.to_thread`) runs `movers` and `notify`; tests replace it.
Review fixes (revision 2.6): the bar venue's REST reach comes from the public `FeedHub.rest_reach_s(venue)`
(None when it serves no 1m bars). A REST call of the start or a switch that is rate-limited waits out
`retry_after` (at least 5 s, at most 120 s) instead of asking again 2 s later, and a venue that refuses the
region is not asked again; the 1m replay of a symbol a book holds is tried up to 6 times, and only then is
its downtime unreplayable (its positions close `risk_off`). A `risk_off` of the start or a switch closes at
the first replayed 1m open after both the symbol's `perps_last_bar` and each position's open (else the last
stored close, at the clock), never at a time before the position opened; a held symbol without
`perps_last_bar` counts from its positions' own last check (`checked_t`, else the minute before it
opened). Live settlements start a minute before the start's `now` (the end of the replay's funding window),
so a replay that runs past a settlement time loses none (one already paid is taken once). The hub's run and a
monitor's run are supervised: one that ends (a bug) is logged and started again after 30 s. A failure is
counted in `errors_1h` every time and logged at most once a minute per place. Bars a failed write could not
save are kept for the next flush; a failure while saving at shutdown is logged, never raised. A periodic task
due more than one period ahead of the clock (a clock stepped back) is due at once, so the heartbeat never
stops for the size of the step. `loop_lag_ms` is null until the loop has measured a lag.

- **Start** (rule 3; the replay below runs through `Sequencer.begin_replay`, `bar_1m` and `end_replay`,
  6.11b): refuse unless paper mode; with `enabled: false`, write `perps_health` `{"ts",
  "paper": true, "disabled": true}`, log once and sleep until stopped (exiting would make the container
  restart in a loop); open the store (a foreign or other-version file raises `StoreError` and the engine
  stops with that message, 6.12); build the books and the shadow run (each Book restores its broker and
  its used trigger ids from the store as it is built, 6.11; restoring again changes nothing); record the
  start (`kv perps_starts`,
  see below); choose the venue; pick the seam U = 00:00 UTC yesterday, or 00:00 UTC of the day that holds
  `perps_last_bar[symbol]` when that is earlier and open positions exist; seed every timeframe up to U
  from `store.bars(src=venue)` topped up from REST (6.14), feeding the seeded 5m bars to the volume
  baseline (10m from `resample(seeded_5m, "10m", until=U)`); then **replay** the 1m bars from U to now,
  the symbols merged by time, through the steps of the backtest (6.18 steps 1-4) for every book and the
  shadow run: the BarStore and the baseline take
  every bar; funding settlements, `expire_pending`, `fill_pending` (closes queued during the replay fill
  at the next replayed open), `rearm` and the exits run only for bars with `t > perps_last_bar[symbol]`
  (worst case, `now = bar.t + 60`); the event state for bar `t` is `EventCalendar.state(t + 60,
  news.upcoming(t + 60))`; funding comes from the venue's funding history (else the last known rate,
  `meta.funding_estimated`). No entry decisions on replayed bars. `checked_t` and `funding_ts` make a
  bar or a settlement that was already processed before the restart a no-op (6.10). If the gap cannot be
  replayed (U is older than the bar venue's `rest_reach_s`), the seam falls back to yesterday and each
  open position closes with `Book.close(symbol, px, ts, "risk_off", meta={"gap_unreplayable": True})`
  (6.11), `px` being the worse of its stop and the first available price (`close` moves it against the
  position like any market close). Journal "replayed N min after restart". Only then start the hub.
- **Bars are saved**: every seeded and every closed 1m, 5m, 15m, 30m, 1h, 4h and 1d bar is saved
  (`store.save_bars`, `src` = the venue), so a restart and `parity` can seed from the store; 1d bars are
  never pruned (6.12).
- **Trades** (`Sequencer.trade` and `tick`, 6.11b): every trade goes first to the BarStore with the hub's
  `recv_ts` (for a trade the hub held during a backfill, the time it was received, never the time it is
  handled, so the skew stays true), and the bars it closes are handled first, as below (a decision bar
  among them is decided in its boundary's batch, Decisions). A trade the BarStore refuses (another venue's,
  rule 5; one of a minute already closed, whose bar was that minute's check; a malformed one) goes no further
  (revision 2.6 review fix: a late price checked against a stop that trailed since would close spuriously, and
  its time is not a fresh trade). Then, **in this order**: (1)
  `fill_pending(symbol, px, ts, spread_frac=..., in_event=...)` for every book, and
  `ShadowBook.fill_pending(symbol, px, ts, spread_frac=..., in_event=...)` with the same `in_event`, so a
  live shadow fills at the same trade as the books, with the same slippage (6.11); (2) every book's
  `on_tick` with the running low and high since the previous check (checks are never throttled; only
  saving, health and alerts are); (3) every book's `on_mark` when a mark arrives (marks come with the ctx
  samples, 6.14). `px` and `ts` are the trade's price and time, `spread_frac` the latest book's and
  `in_event` the current minute's (6.11; the Sequencer takes the state at the minute's start for the fills
  and at its end for `on_tick`, as for that minute's bar check, 6.11b). What these calls return (fills,
  Decisions, closed pieces, shadow outcomes) feeds the alerts and health. Every closed 1m bar (closed by a
  trade, by flush or by a backfill) goes through `exit_inputs(bars, symbol, event, pcfg=pcfg)` and every
  book's `on_bar_1m` (then the shadow's); after every book has processed it, `perps_last_bar[symbol]`
  moves in its own transaction (6.12). Every closed 5m bar adds its `rolling_volume` sample to the
  baseline; every closed 15m bar calls `rearm` on every book.
- **Event windows** (the minute turn of 6.11b): each minute while the event state's `blackout` is True
  (any source; a missing state counts as a blackout, 6.6), every book's `cancel_entries(now)` runs before
  that minute's trades reach `fill_pending`, so an entry queued before a window opened never fills inside
  it (6.11). The minute's `in_event` comes from the same state (real sources only, 6.5).
- **Liquidation sources**: `InputState.liq_since` is a copy of `hub.liq_sources()`, taken for every
  snapshot: a source leaves it when its stream disconnects and comes back with the reconnect time (6.14),
  so its 6-hour warm-up starts again (6.6 rule 4; requirement 6 below).
- **Late bars, empty minutes, lost gaps** (6.14): `on_bars` with 1m bars at or before the last processed
  minute saves them and passes each to every book's `on_late_bar` and the shadow's (checked against the
  stop in force when its minute began, 6.10); `on_empty` calls `BarStore.clear_gap` and handles the bars
  it returns like flush's (5m: the baseline; 15m: `rearm`), a decision bar among them decided at once as
  of its `tf_end` while that decision is still fresh (Decisions, below), before the held trades are
  delivered; `on_gap_lost` closes the affected positions with `Book.close(symbol, px, ts, "risk_off",
  meta={"gap_unreplayable": True})` (6.11, 6.14; a key the broker writes itself is dropped, 6.10). The hub
  calls every sink method synchronously on its loop; a method that returns an awaitable is refused (6.14),
  so the sink does its work inline or queues it.
- **What the built modules need from the engine**: hub status rows saved with `store.set_feed_status`
  (one row per source, kind and symbol) and shown with `FeedStatus.symbol` (the trades rows are per
  symbol); each book's `ExitManager(exits_cfg, costs)` built with the costs section (it needs
  `event_slip_mult`, 6.9); the book's `decision_tf` passed to `breakout_levels` and `target_levels`
  (6.4); 10m seeds made with `until=U` (6.1); the Strategy built with `tz` (`volume_baseline.tz`, else
  `timezone`, 6.7); `readiness(..., now=now)` and `exit_inputs(..., pcfg=pcfg)` (6.6); the returns of
  `ShadowBook.fill_pending`, `on_bar_1m`, `on_late_bar` and `settle_funding` collected (6.11).
- **Requirements for the engine (revision 2.5)**, from the live check of every data feed against the real
  APIs and the Phase 2 follow-up. Revision 2.6: requirements 8, 13, 14 and 15 are met by `timing.Sequencer`,
  6.11b, which `engine.py` drives as 6.11b says, and requirement 5 is the `events` callable it gives it;
  `engine.py` meets 1 to 8 and 11 to 15 (each marked **met** below); 9, 10 and 16 are checks on the VM before
  the first deploy, and `cli.py` now provides the probe of 9 (`perps status --probe`, below). The engine must:
  1. total liquidations by `Liquidation.ts`, the venue's time, never by their arrival: OKX records can
     come 20 minutes late, and once a batch came over an hour and a half late (6.14); **met**: each record
     goes into the 5-minute bucket of its own time, buckets kept in time order, one older than 6 hours dropped;
  2. treat `hub.blocked()` as final for the run: show it in health and expect no retry (there is no
     `blocked_retry_hours`, 6.14); **met**: health `blocked`;
  3. expect `on_venue` at once when the bar venue is blocked: from a US region Binance answers HTTP 451
     and the hub moves to Hyperliquid without waiting `venue_failover_s`; **met** (any `on_venue`, at any time);
  4. never ask `hub.backfill` for `1w` or `1M` (it serves 1m to 1d only, and Hyperliquid's own weekly and
     monthly bars are not the desk's): `seed("1d")` builds both (6.1, 6.14); **met**;
  5. pass `news.upcoming(now)` to `EventCalendar.state` unchanged, None included: past the calendar's
     covered days (normally from Saturday 00:00 New York) None is expected and the fixed windows take over
     (6.5, 6.15); **met**;
  6. copy `hub.liq_sources()` into `InputState.liq_since` for every snapshot, so a source counts for the
     cascade guard only after its 6-hour warm-up (6.6 rule 4); **met**: copied before every Sequencer call
     that can decide;
  7. leave `RateLimited` waits to the hub and show rate limits (HTTP 429, 418 and Binance's WAF 403) in
     health, so a venue limit is seen before it becomes a ban; **met**: health `rate_limits`, the status rows
     whose detail names 429, 418, a rate limit or the WAF;
  8. place Hyperliquid's funding settlements on the hour (its rows come a few milliseconds late) before
     matching them to a position's `funding_ts` (6.10, 6.14); **met** (the restart replay's history rows go
     through `on_the_hour`; live settlements are made at whole multiples of the interval);
  9. on the first deploy, check from the VM (`perps status --probe`) that OKX answers on port 443, that
     Bybit's handshake connects (a 403 naming the region turns it off for the run, any other 403 is
     retried), and whether Binance answers HTTP 451;
  10. capture a day of Binance metrics samples beside `/futures/data/openInterestHist` from a machine
      Binance answers, to settle `METRICS_KNOWN_AFTER_S` (the VERIFY of 6.16);
  11. show Polymarket's "page 2 failed: ..." status note in health: the first page alone still holds the
      100 busiest markets (6.15); **met**: health `notes` (and the `feeds` row);
  12. keep in mind that each Binance stream connect first sends one REST ping (weight 1, 6.14): a
      reconnect loop must back off as the hub's does, so the pings never add up to a limit; **met** (the
     engine leaves reconnects to the hub);
  13. pass every late 1m bar to every book's `on_late_bar` and the shadow's: it is checked against the
      stop in force when its minute began, so a stop that trailed up later no longer gives a spurious
      close, and a fill carries `meta["late_gap"]` (6.10);
  14. decide a late batch (a decision bar closed by a backfill) against the book state as of the boundary,
      as the backtest does (6.18, requirement 2): fills, exits and funding that came in between must not
      change that decision (the gate still runs again at the fill, 6.11);
  15. read a late batch's inputs as of the boundary: `features.py` accepts a sample stamped up to 300 s
      after `now` (`_MAX_FUTURE_S`, for clock skew), so a batch run seconds after the boundary could
      otherwise read a ctx, book or liquidation from after it;
  16. on the VM, check `config.yaml` for `stale_after_s.liquidations` and `blocked_retry_hours` before the
      first start: both are refused as unknown (section 4, section 9).
- **Venue switch** (`on_venue`): the contract of 6.14 (new BarStore, baseline and InputState, seeded from
  `store.bars(src=new)` plus REST to a new seam; `venue_switch` stale until ready). As built: `on_venue`
  adds `venue_switch` to the stale names and holds every later sink event in order (at most 20,000, the
  oldest dropped and counted); the next `step` settles what is due on the old Sequencer, seeds the new venue
  to the seam 00:00 UTC yesterday, builds a new Sequencer with the same books and shadow run, replays the 1m
  bars from the seam (books acting after `perps_last_bar`, as at the start: a symbol no book holds acts from
  the minute before the replay), removes `venue_switch` and releases the held events. The liquidation buckets
  and sources carry over (they do not depend on the bar venue). Open positions are not tagged
  `meta.venue_switch`: only the broker writes positions (6.11). Review fixes (revision 2.6): `on_venue` compares
  the venue with the one the engine is on or moving to, so a hub that moves back before the step, or again
  while a switch seeds, is followed (the events held for the venue it left are dropped and counted, since the
  next replay covers their minutes); a switch the hub overtook keeps holding and switches again at the next
  step; a switch that fails keeps holding, keeps `venue_switch` and is tried again 30 s later, never leaving the
  engine holding for good. Live settlements restart a minute before the switch's replay began.
- **Decisions** (since revision 2.6 made by `timing.Sequencer`, 6.11b, which also holds every book event at
  or after a boundary until the boundary is decided, and the minute turn of a boundary minute until then):
  once per decision boundary, at `tf_end + grace_s` after every symbol was flushed, the
  engine decides **as of the boundary**: `now = tf_end(B)` of the decision bar B, the `now` the backtest
  uses (6.18), for `snapshot_inputs`, `build_snapshot`, `evaluate`, `decide_all` and
  `ShadowBook.consider`, so the entries it queues fill at trades after `tf_end` and the decision equals
  the one a replay makes. A decision is fresh while the engine's clock is at most `decision_max_delay_s`
  past that `tf_end`. The boundary's batch holds the symbols whose decision bar has closed: snapshots ->
  `evaluate` -> `decide_all` and the shadow run. A symbol whose decision bar is still open waits: no
  trade of its last minute reached the engine (the minute had none, or the stream was down), so the hub
  holds the next trades until REST has backfilled that minute, at the earliest `SETTLE_S` (5 s) after the
  boundary. The bar closes when the backfill delivers that minute's bar (`on_bars`) or clears the minute
  (`on_empty` -> `clear_gap`, 6.1, 6.14), or when a later minute begins. When it closes while the
  decision is still fresh, the symbol is decided at once in a batch of its own (its own snapshot,
  `decide_all` and shadow run), as of that `tf_end` and before the held trades reach `fill_pending`, so
  its entries fill at the next trade. A symbol not decided while its decision was fresh (its bar still
  open `decision_max_delay_s` after the boundary, or a batch that ran late because the engine fell
  behind) is not decided for that boundary at all: every book journals `note_skip(symbol, now,
  "replayed", "decision bar too old: no entries")`, as of the boundary, and the bar is not decided when
  it closes later (after a failed backfill, or when the stream comes back). `step()` calls every book's
  `expire_pending(now)` every second. Trade alerts for `alerts.trade_books` are queued as positions open
  and close.
- **Funding**: section 6.14. `costs.funding: false` turns funding off.
- **Alerts** (when `alerts.enabled` and the Telegram owner settings exist), per 6.19:
  - Every `alerts.poll_s`: `movers()`, then `alerts.mover_alerts(movers, perps_market, state, now,
    pcfg["alerts"])` with the state read from kv `alert_state`, then the returned state written back to
    `alert_state` and each text delivered. `fetch_movers` and `deliver_text` block (synchronous httpx, a
    15 s timeout per read and no overall deadline), so both run in a worker thread, never on the loop, and a
    poll is skipped while the previous one is still running.
  - `perps_market` is the heartbeat's `market` rows with `perps_market[symbol]["held"]` set to the number of
    open positions on that symbol in the `alerts.trade_books` books (0 when none), so "held" agrees with the
    trade alerts the owner has seen. Without the mark every perps alert says `not held`, even while a book
    is long. Meme rows carry no mark: the perps process does not read the meme runner's files, so a meme
    alert says `not held`.
  - Trade alerts for `alerts.trade_books`: `trade_alert("open", book, position)` when a position opens;
    `trade_alert("close", book, row)` when one closes, where `row` is the piece itself for a partial close
    (it reads `✂️ PARTIAL`) and, for the final close, the position's combined row (piece 0: the row of
    `broker.recent_positions()` with the closing piece's `id`). The final piece alone would show only that
    piece's net, R and hold. `max_per_hour` caps mover alerts only (6.19): trade alerts go out as positions
    open and close. With `alerts.explain` (default true) each carries the journal's short explanation of
    that entry, partial or exit (`trade_alert(..., explain=note.short)`, 6.22). The engine may append each trade alert's send time to `state["sent"]`, so a busy
    trading hour leaves less room for mover alerts.
  - Delivery is `notify(text)` in the worker thread; a failed send is logged and dropped, never retried in a
    loop. Tests replace `alerts._sleep` (the one `retry_after` wait) rather than wait.
  - The engine never calls `getUpdates` (the meme runner owns the Telegram long-poll).
- Tasks: hub, flush (1 s), decisions, funding, heartbeat and health (10 s), equity (5 min), ctx sample (1
  min), prune (daily, in batches), news, Polymarket, alerts. Shutdown on SIGINT/SIGTERM drops pending
  orders (journaled), leaves positions open and saved. As built, `step` runs the flush, decisions and
  funding every second; the minute task also saves the feed status rows (hub, news, Polymarket), refreshes
  `InputState.news` and `polymarket` from the monitors and rebuilds the health snapshots; the first prune
  comes an hour after the start; a lost gap with no trade within 60 s closes at the last price. Live
  funding: at each whole multiple of the venue's interval (the ctx's, else the last settlement's, else 1 h
  on Hyperliquid and 8 h elsewhere), the latest ctx rate before it, `estimated` when that sample is older
  than `stale_after_s.ctx` or only the last settled rate is known; the mark is that sample's when fresh,
  else the last trade price.
- **Health** (`kv perps_health`, every 10 s), consumed by the desk report. Units: `chg_1h`, `chg_24h` and
  `oi_chg_1h` are fractions (0.031 = +3.1%); `funding_8h` is a fraction per 8 h; `buy_ratio_1h` is 0..1;
  `volume_z` is in σ; liquidations in USD; trends are +1 / 0 / -1 or null (unknown).

```json
{"ts": 0, "version": "abc1234", "started_at": 0, "paper": true, "disabled": false, "venue": "hyperliquid",
 "setup": "06 · Two speeds", "setup_since": 0,
 "books": {"base": {"equity": 0, "open": 0, "open_risk": 0, "day_net": 0, "paused": "", "trades": 0, "opens": true}},
 "market": {"BTC": {"price": 0, "chg_1h": 0, "chg_24h": 0,
                    "trends": {"1w": 1, "1d": 1, "4h": 0, "1h": -1, "15m": null},
                    "funding_8h": 0, "oi_chg_1h": 0, "buy_ratio_1h": 0, "volume_z": 0, "regime": "trend",
                    "liq_1h": {"long_usd": 0, "short_usd": 0}, "readiness": [], "skew_s": 0}},
 "intel": {"next_event": {"title": "", "ts": 0, "kind": "CPI", "source": "forexfactory"},
           "headline": {"title": "", "first_seen": 0, "assets": ["BTC"]},
           "polymarket": [{"question": "", "price": 0, "d24h": 0}]},
 "feeds": [{"source": "hyperliquid", "kind": "trades", "symbol": "BTC", "ok": true, "age_s": 2, "detail": ""}],
 "errors_1h": 0, "loop_lag_ms": 0, "decisions_1h": 0, "cpu_pct_1h": 0, "rss_mb": 0,
 "best_skip_1h": {"symbol": "SOL", "side": "long", "score": 68, "reason": "funding crowded"},
 "parity": {"ts": 0, "agreement": 0.0}}
```

  Any value may be null (unknown). `liq_1h` is null when liquidations are unavailable. `paused` is the
  book's `RiskGate.status` line (6.8). What the desk reads (6.20): `ts` and `paper` (fresh means `paper`
  is true and `0 <= now - ts <= 45`; the engine beats every 10 s); `disabled`;
  `started_at` (uptime); `version` (shown when it differs from the check-in's `CTMC_VERSION`); `venue`;
  `books.base.equity` (only while fresh) and `books.base.paused` (a fallback for the desk's own status
  line); every `market[symbol]` key above except `volume_z` (kept, with "Snapshot N old", when the beat is
  stale), where `trends` values are the integers 1, 0 and -1, `readiness` lists what a symbol still
  waits for, as the phrases of 6.6 (`["1w trend 98/105 bars"]`, `[]` when ready; the desk shows up to
  four, each cut to 32 characters) and
  `skew_s` is in seconds; `intel` (a fallback when the intel file cannot be read); `feeds`, one row per
  source, kind and symbol (the desk shows the first 40), `age_s` in seconds and `detail` the reason a row
  is not `ok`; `errors_1h`, `loop_lag_ms`, `decisions_1h`, `cpu_pct_1h` (percent) and `rss_mb`;
  `best_skip_1h` (a fallback); and `parity`, copied from `data/perps-parity.json` (6.18) as `{"ts",
  "agreement"}` and read only when that file does not exist. Health may also carry the unfilled gaps of the
  last 24 hours, the lost gaps and the BarStore's late counters (as built: `blocked`, `rate_limits`,
  `notes`, `lost_gaps`, `late`, `replayed_min`, `deferred`, `switching`, `alerts`; `market` rows are
  rebuilt each minute from a snapshot as of that minute, their `price` from the last trade, and
  `funding_8h` is the settled rate, else the rate accruing now); no keys are fixed for them yet, and the
  desk shows none of them.
- **What the desk and the alerts need from the engine** (6.19, 6.20), besides the heartbeat:
  - kv `perps_setups`: a JSON list of `{"name", "version", "since"}`, oldest first, the last 50: a row is added at a
    start when `setup` or the version differs from the last row's. `setup_since` in the heartbeat is worked out
    from it, and the desk reads only the heartbeat.
  - kv `perps_starts`: a JSON list of start times in epoch seconds, oldest first; each start appends one
    and the list keeps the last 50 (the desk also reads `{"ts": ...}` items). While fewer than 50 are
    kept, the desk takes the oldest as the first start ever, not a restart.
  - kv `alert_state`: the state `mover_alerts` returns, saved after every poll (above).
  - `data/perps-parity.json`, written atomically by `perps parity` (6.18): `agreement` (a fraction, 0..1)
    and `ts` (when the check ran, epoch seconds), or `{"status": "insufficient_seeds", "missing": [...]}`;
    the desk reads at most 64 kB of it.
  - Stored rows the desk reads: every closed piece and open position of every book (the broker saves
    them, 6.10); equity samples of every configured book (the 5-minute task; the desk's equity fallback
    takes one at most 15 minutes old, and the chart shows 7 days); ctx samples every minute (the mark
    fallback takes one at most 2 minutes old); the closed `1m` and `report.chart_tf` bars; every decision
    with its `side`, `score`, `code` and `reason` (the best skip); the shadow outcomes (the filter ranking);
    and the feed status rows with `FeedStatus.symbol`.
  - The heartbeat is written with `paper: true` and a `ts` from the engine's clock; a heartbeat dated in
    the future reads as a clock fault on the desk.
- **CLI**: `python -m ctmc perps run`, `perps status [--probe]`, `perps report [--days N]`, `perps download
  --symbols BTC,ETH,SOL --start YYYY-MM-DD --end YYYY-MM-DD --dest DIR` (fetches `history.backtest_files`),
  `perps backtest --data DIR --start ... --end ... [--books a,b] [--out DIR] [--check] [--force]`, `perps
  parity [--days N]`, `perps compare --mine FILE [--days N]`. One runner per database
  (`data/perps-runner.sqlite` lock, like the meme runner). `--probe` asks every configured venue once and
  prints which answer from this machine.
  **As built** (`ctmc/perps/cli.py`; where this paragraph and the code disagree, the code wins): `--config FILE`
  (default `config.yaml`, before or after the command) is read with `yaml.safe_load` and validated by
  `config.perps_config`; an invalid section exits 2 with the setting's name (a VM config that still sets
  `stale_after_s.liquidations` or `blocked_retry_hours` is caught here, requirement 16), and a missing file means
  the defaults. `.env` is loaded through `ctmc.env`. Exit codes: 0 done, 1 a runtime failure (no store, a
  `StoreError`, a download error, a busy lock, nothing answers a probe), 2 a refused request (usage, `--live`,
  a bad date, an in-repo path). Dates are UTC, `YYYY-MM-DD` (midnight) or `YYYY-MM-DDTHH:MM`; `--end` is
  exclusive (the midnight after the last day), and download and backtest both use `first_day = date(start)`,
  `last_day = date(end - 1 s)`. Heavy modules are imported inside the command that needs them.
  - `run [--minutes N] [--data-dir DIR] [--no-alerts]`: refuses `--live` and `--i-understand-the-risk` before
    anything is built; holds an exclusive SQLite transaction on `DIR/perps-runner.sqlite` for the whole run (a
    second runner on the same directory exits 1; the OS frees the lock if the process dies); builds
    `httpx.AsyncClient(timeout=20, follow_redirects=False)`, `FeedHub(pcfg, http)`, `NewsMonitor` (its section
    with `stale_after_s` and `after_min` = the longest event window's after-minutes) and `PolymarketWatch` on
    `DIR/perps-intel.sqlite`, `PerpsStore(DIR/perps.sqlite)`, and, unless `--no-alerts`, a synchronous
    `httpx.Client(timeout=15)` for `notify = alerts.deliver_text` and `movers = alerts.fetch_movers` (None
    when `report.meme_watchlist` is empty); then `asyncio.run(engine.run())`, which installs the SIGINT and
    SIGTERM handlers and starts the hub and the monitors itself. `--minutes N` calls `engine.stop()` N minutes
    after the start (the seeding included), so a smoke run can go into a temporary `--data-dir`. A
    `StoreError` (from the store or from `start`) prints its message and exits 1; a `ValueError` (paper only,
    `CTMC_PERPS_LIVE`) exits 2. The clients and the store are closed after the engine's own shutdown.
  - `status [--probe] [--timeout S] [--data-dir DIR]`: opens the store read-only and prints the heartbeat (fresh
    when `paper` is true and it is at most 45 s old, as on the desk; disabled; or STALE), version, uptime, bar
    venue, each book's health row, each symbol's market row with its readiness items (each cut to 32
    characters), `blocked`, `rate_limits`, `notes`, the hourly counters, the parity rate, the feed rows of the
    heartbeat (else the stored feed status rows, first 40), the number of starts and the open positions.
    Without a store it says so and exits 1. `--probe` builds every source of `sources.bars` and
    `sources.liquidations` from `feeds.hub.VENUE_CLASSES` with its websocket connect wrapped to record the
    handshake and its host:port, and asks each once, all at once, public endpoints only: REST candles (1m, the
    last 10 minutes, first symbol) for a bar venue, and one stream per venue (trades for a bar venue,
    liquidations otherwise) held until its first message or `--timeout` (15 s). Failures are read through the
    venues' own code (`Blocked`, `RateLimited`, the Bybit and OKX 403 rule, Binance's REST ping before a
    stream), so a row says "refused for this region (... HTTP 451)", "rate limited", "failed (...)", "handshake
    ok on host:443; no ... message" (normal for a calm liquidation stream) or "streams on host:port". It
    then names the bar venue the hub would choose from here (the first of `sources.bars` whose REST answers)
    and the liquidation streams that connect; it exits 1 when nothing answers.
  - `report [--days N] [--data-dir DIR]`: per configured book, `stats.summarize` of the pieces closed in the last
    N days (30) with the book's starting equity and its stored equity samples: positions, wins and losses, win
    rate, expectancy R with its interval, net, max drawdown, liquidations and the verdict; the open positions per
    book; base's top skip codes; and `backtest.format_losers(losers_by_exit(...))`.
  - `download --symbols --start --end --dest [--warmup-days N] [--no-verify]`: `history.backtest_files` for each
    symbol (warm-up from `backtest.warmup_days` unless given), `history.download` through
    `httpx.AsyncClient(timeout=60, follow_redirects=False)`; prints how many files are ready (downloaded now or
    already verified), not published (404) and failed their checksum (exit 1, run again to retry); a
    `HistoryError` prints its message and exits 1.
  - `backtest --data --start --end [--books a,b] [--symbols ...] [--out DIR] [--check] [--force]`: refuses (exit 2)
    when `/proc/meminfo`'s MemTotal is under `backtest.min_mem_gib`, unless `--force`, which also lowers the
    process to `nice 19` (an unknown MemTotal runs); refuses unknown books; then `load_data(data, symbols,
    start, end, warmup_days)`, `Backtester(pcfg, data, books=..., calendar=load_calendar(events.file) or None,
    check=..., journal=True)`, `write_report(res, out)` (with `journal.md`, 6.22) (default `data/private/backtest-START-END`, git-ignored), a short
    table per book and the losers-by-exit table. A `ValueError` (no 1m history: "run `perps download` first")
    exits 1.
  - `journal [--days N] [--book NAME] [--data-dir DIR]` (6.22): prints the explained journal of the last N days
    (default 1, today counting as one; 0 < N <= 400) from `DIR/perps-journal/YYYY-MM-DD.md`, oldest first;
    `--book` keeps that book's entry, exit and partial blocks and the one-line items that name it. No journal
    folder: a sentence and exit 1; an unknown book: exit 2.
  - `parity [--days N] [--data-dir DIR]`: `parity(pcfg, DIR/perps.sqlite, now - N days, now,
    out=DIR/perps-parity.json, calendar=load_calendar(events.file))` (N = 7); prints the status, agreement,
    counts, the normalized differences, the positions open at the start and the first mismatches, or what an
    `insufficient_seeds` result is missing. No store: exit 2, nothing written.
  - `events.file` is read relative to the working directory, else to the repository root, as the engine does.
- **Entry point**: at the very top of `ctmc/__main__.py`, before its heavy imports: `if sys.argv[1:2] ==
  ["perps"]: from ctmc.perps.cli import main; sys.exit(main(sys.argv[2:]))`. The perps process never
  imports the meme stack. `_load_dotenv` moves to `ctmc/env.py` and is re-exported from
  `ctmc/__main__.py`.
  As built: the dispatch follows the module docstring, `from __future__` and `import sys`, so `python -m ctmc
  perps ...` loads only `ctmc`, `ctmc.env` and `ctmc.perps.cli` before the command runs, and the run path adds
  `ctmc.alerts` and `ctmc.perps.*`; a test checks that `perps --help` and importing the CLI, the engine, the
  backtester, the hub, news, Polymarket and alerts load none of `ctmc.models`, `ctmc.storage`, `ctmc.report`,
  `ctmc.strategy`, `ctmc.config`, `ctmc.runner`, `ctmc.desk` or `rich`. `ctmc/__main__.py` imports
  `_load_dotenv` from `ctmc.env`, so `from ctmc.__main__ import _load_dotenv` is the same function.
- `perps compare` puts the owner's own exported trades next to the books, locally: a CSV whose columns are
  matched case-insensitively with common aliases (open/close time, symbol, side, entry, exit, size or
  notional, leverage, realized PnL, fees). It prints, to the terminal only, trades, win rate, average win
  and loss, profit factor, average hold, losses split into stop-outs and liquidations, and P&L by Pacific
  hour for the owner and for each book. The file is never copied into the database or the repository; a
  path inside the repository is refused unless it is under `data/private/` (git-ignored).
  As built (`perps compare --mine FILE [--days N] [--tz ZONE] [--data-dir DIR]`): the path is resolved (links
  followed) and refused (exit 2) when it lies in the repository outside `data/private/`, is not a file or is
  over 50 MB; the file is opened read-only once and never written, copied or logged. The delimiter is sniffed
  (`,`, `;` or tab); a header is normalized (lower case, a parenthesised unit such as "(USDT)" dropped, other
  characters to `_`) and matched against `cli.ALIASES` (open and close time, symbol, side, entry, exit, size,
  notional, leverage, realized PnL, fees and a close type or reason column). A file without a time column, or
  without a PnL column and the entry, exit and side to compute one, is refused. A row's net is its realized
  PnL as exported, else (exit - entry) x size x direction - fees; a row without a close (or open) time or a
  net is skipped and counted. Times are epoch s, ms, µs or ns, or ISO-like text; text without a zone is read
  in `--tz` (UTC). A loss ended in a liquidation when its reason names one (liquidat, liq, ADL, forced) and
  in a stop-out when it names a stop (stop, stop loss, SL, triggered); without a reason column the losses are
  shown as "the export does not say how they ended". The books' rows are `stats.positions_from_pieces` of
  the pieces closed in the window (a stop is any `STOP_REASONS` code). The table gives, for "you" and each
  book, trades, win rate, average win and loss, profit factor, average hold in hours, net and the losses by
  ending; then P&L by the hour the trade opened in the desk's `timezone` (Pacific). The owner's P&L is
  labelled as exported (exchanges differ on whether fees are already off); the books' is after fees,
  slippage and funding.
### 6.22 explain.py and journal.py — the explained journal

The owner asked that "everything done good or bad must essentially be descriptively said why and how it came
to the conclusion and such so it's a continuous learn what I just did". So every paper decision is written in
plain English, with the numbers that made it, and every result ends with what it teaches.

```python
# explain.py (pure: no clock, no I/O, no network, no AI call)
@dataclass
class Note: kind: str; ts: float; book: str; symbol: str; short: str; full: str; data: dict
def explain_entry(decision: Decision, pos: Position, vcfg, pcfg, *, waited_s=None, retest=None) -> tuple[Note, EntryInfo]
def explain_exit(trade: ClosedTrade, pos: Position | None, vcfg, pcfg, info: EntryInfo | None = None) -> Note
def explain_partial(piece: ClosedTrade, pos: Position | None, vcfg, pcfg) -> Note
def explain_skips(decisions: Sequence[Decision], tz, queued=()) -> Note        # one setup, every book
def explain_order_end(decision: Decision, tz, *, created_at=None, retest=None) -> Note
def explain_rollup(start, end, counts: Mapping[(book, code), int], tz, repeats=0) -> Note
def ladder_steps(plan, side, symbol, risk_cfg, costs, mmr, max_leverage) -> tuple[list[str], bool]
def lessons(trade, pos, info, vcfg) -> list[str]
# journal.py
class Journal:      # __init__(pcfg, books=(), *, emit=None); on_entry(entry) -> Note | None; tick(now); finish()
class JournalWriter:  # __init__(folder, tz, *, keep_days=90, max_bytes=16 MiB, hard_bytes=1.5 x); add; flush(now); prune
class StreamWriter:   # one stream (a backtest's journal.md); add
def read_journal(folder, now, tz, days=1.0, book=None) -> list[str]
```

- **What is explained.** An entry: the setup kind and side; the score and each part (`trend 24.6/30`, from
  `Decision.components` and the book's `weights`); bias, regime, signed extension, volume z, taker share, OI
  change, funding and spread (from `Decision.features`); the setup's own reasons, which carry the trend per
  timeframe (`1w ▲ 1d ▲ 4h ▲ 1h ▲ 15m ▲`); a reasoning chain (the trigger and its level, the trend against the
  book's `bias_min`, the regime, the score against `min_score`, the room against `min_rr`, any filter
  warning the book ignores, the portfolio checks); and the size math: the fill and how it filled (market, or
  a maker retest, and how long after the decision), the stop and the rule that placed it (6.7 per kind and
  basis), whether the book moved it out to its floor (the setup's own `stop_pct` against the placed distance,
  with the floor's parts), the liquidation price and distance and how far toward it the stop sits against
  `liq_buffer`, the leverage rung and **why each higher rung was skipped**, margin, notional, the planned loss
  (1R) with fees and the modelled costs, the target and the management rules. An exit, partial, stop, trail,
  target, time, trend flip, event, liquidation, `risk_off` or `end_of_data`: the reason in plain words, the
  stop's path (from `Position.stops`: the first row, the first move of each kind, the newest moves, and how
  many were left out), the state flags (breakeven, trail, flip, partial, event protect), the slippage of a
  stop fill against the stop, entry and exit prices, the hold, the result in $ and in R after fees and
  funding (the combined row of the whole position, piece 0, when the book has it), the excursion, and the
  lessons. A skipped setup: one line for every book's skip of it, grouped by code with the code's meaning
  (`CODE_MEANINGS`, one per `SKIP_CODES` code) and one book's own sentence (the values behind it), plus the
  books that queued an entry. A waiting entry that ended without a fill (expired, cancelled for an event
  window, moved, refused at the fill, dropped): why, and how long it waited. An hour's roll-up: skip counts by
  code, all books, then per book.
- **Recorded versus worked out.** Nothing new is recorded on any position or plan: the leverage rung's reason
  is `ladder_steps`, a replay of `plan_trade` steps 3 and 4 with the plan's own fill, stop, stop fill and cap
  and the book's settings; it returns False, and the text says the plan's leverage stands, when the replay
  does not land on the plan (a test checks that it always lands across symbols, sides, stops, caps and
  books). The liquidation distance is `|fill - liq| / fill` from the plan (else the position).
- **What this teaches** (`lessons`): fixed templates filled from the trade's numbers, in rule order: a data
  gap (`risk_off` with `gap_unreplayable`) or the end of a backtest says the result teaches nothing about the
  setup; a liquidation names its distance against the stop's (or funding that used up the margin); a losing
  stop on a breakout or Donchian taken in a `range` or `chop` regime reads "breakouts against a ranging
  regime failed here", else a stop within 30 minutes "the idea was wrong quickly", else how long the stop
  held; a fill past -1.3R says the price jumped through the stop; a loser that was +1R or better with the
  stop never moved names the breakeven and trail rules; breakeven says it did its job; a trail says how much
  of the peak it let back (or kept) and how far behind the best price it trails; a time exit says which
  hold applied and why; a filter warning the book ignores (`ignore_blockers`) is named on a loss, and on a
  win as "won despite"; and every strategy exit ends with "One trade proves nothing; see the book's record
  after 100 trades." Nothing is invented and nothing calls a model.
- **Telegram** (6.19, 6.21): the short text (about four lines, cut to 1,500 characters) goes under each trade
  alert of `alerts.trade_books` when `alerts.explain` is true (the default).
- **The day files.** The engine writes `data/perps-journal/YYYY-MM-DD.md` (markdown, a header, then the
  Notes, newest at the bottom) and `YYYY-MM-DD.jsonl` (one JSON row per Note: its `data`, with `type`)
  beside the store, one pair per day of the desk's `timezone` (Pacific, the day the owner lives in); an
  in-memory store writes none. Notes are dated by their own event time. `Journal.tick(now)` runs in the
  engine's flush each second (the skip groups of that second, and the roll-up of each hour that ended), and
  `JournalWriter.flush(now)` appends them with one open per file. Files more than `retention_days.decisions`
  (90) days before today are pruned once a day; names that are not day files are left alone. Size guard: a
  day file past 16 MB takes no more skip lines, waiting-order lines or roll-ups (one line says so), and past
  24 MB nothing more that day. A write that fails is logged once and its lines dropped, never raised.
- **Volume.** Skips happen every decision bar, so they are never one line per book per minute: a setup's
  skips form one line; the same setup with the same verdicts within an hour is not listed again (counted in
  the roll-up as repeated); `used`, `replayed` and `shutdown` are bookkeeping, counted in the roll-up and
  never listed. Memory is bounded: open positions, waiting orders and pieces are dropped when they end,
  at most 2,000 skip groups wait for a tick and 4,096 setups are remembered for the repeat check, and the
  writer buffers at most 20,000 Notes.
- **How the collector knows.** An entry's Note pairs the `enter` Decision with the `opened` Position that
  follows it in the same Report. A waiting order's end is told from a skip at the decision by the books'
  waiting entries, noted after each batch of decisions and at each tick (and by the codes `expired` and
  `moved`, which only ever end an order). An exit reads the live Position object the broker changes in place
  (its stop history and flags), noted from the `opened` entry and, after a restart, from the books at each
  tick.
- **It only reads.** The journal never calls a book, broker or gate method that changes anything, and the
  engine and the backtester wrap it so an error in it is logged and never reaches the trading path. The
  parity, end-to-end, backtest and speed-equivalence tests run unchanged.

### 6.23 flow.py, flow_book.py, flow_data.py, flow_desk.py — the "follow the buyers" account

```python
# flow.py (pure: no clock, no network, no store)
class Day(NamedTuple): day: int; usd: float; bought: float; vol: float | None; close: float
@dataclass(frozen=True)
class Ranking: day: int; score: dict[str, float]; vol: dict[str, float]; median_vol: float
@dataclass(frozen=True)
class Held: side: str; usd: float; share: float; moved: float = 0.0      # moved: the price against the entry
@dataclass(frozen=True)
class Order: coin: str; action: str; side: str; usd: float; share: float; reason: str   # action: close | cut | open
def day_rows(hours, before) -> list[Day]
def rank(coins, funding, day, allowed, cfg) -> Ranking | None
def eligible(coins, day, cfg) -> list[str]
def plan(ranking, held, equity, priced, cfg, keep=frozenset()) -> list[Order]
def cut(coin, pos, equity, cfg) -> Order | None
def take(coin, pos, cfg) -> Order | None                 # a short's profit
def due_day(now, hour_utc) -> int
def walk(levels, usd) -> float | None                    # the average price of a market order through a book
def contract(coin) -> tuple[str, float] | None           # Hyperliquid's coin -> (Binance's contract, units)
# flow_book.py
class FlowBook:   # __init__(store, cfg, fee_rate); equity, held, room, lost (marks); resting (day);
                  # open, close, cut, fund
# flow_data.py
class DayArchive: # __init__(store, http, folder=None); days(); async update(coins, day, min_age_days) -> late coins
# flow_desk.py
class FlowDesk:   # __init__(pcfg, store, source, http, *, clock, sleep, say, archive); run, watch, study, status
```

The idea: every trade has an aggressive side, the one that pays the other's price to get in now. Coins whose buyers
have been that side over a week and a month keep doing better than coins whose sellers have, and so do coins whose
shorts pay the longs. How it was found and tested, with its bad stretches, is in `setups/README.md`.

- **The ranking** (`rank`), once a day from finished UTC days only. A coin takes part when Hyperliquid lists it and
  its middle day of the last 7 there is `min_day_usd` or more; when it is among the `top` by the middle one of its
  last 30 days of dollars on Binance (missing days count 0; volume is compared before age, so a young giant takes a
  place); when its first day is at least `min_age_days` back; and when its volatility is known (the root mean square
  of the last 30 days' realised volatility, at least 20 days known). Each coin gets four places from 0 to 1: the mean
  daily share of dollars that aggressive buyers spent over 7 and over 30 days, and minus the mean daily funding over 3
  and over 7 days, on Hyperliquid. Their mean (rounded to 9 digits, so that ties stay ties; a coin without a number
  is neutral on it) is ranked again: the score, 0 (sold hardest) to 1 (bought hardest). Under 30 coins the numbers
  are broken, so there is no ranking.
- **The orders** (`plan`), exits first. Close a long whose score is under `1 - leave` and a short whose score is
  over `leave`, or which has no score any more. Cut a position worth more than `cut_back` times its share back to
  its share. Then fill the free places of each side, strongest score first, with coins at `1 - enter` or more (long)
  or `enter` or less (short) that have a price and are not resting (below). A trade's share of the account is
  `gross / (longs + shorts)` times `median volatility / the coin's`, held between `1 / size_range` and `size_range`,
  and at least `min_trade_usd`. It keeps that share for life; `keep` names held coins whose day is not known, which
  are left alone.
- **A short's profit** (`take`), looked at every minute: once a short's coin has fallen by `short_profit` since the
  entry (at Hyperliquid's mark; 0 = never), the whole short is closed as `take_profit`. The coin is then left alone,
  long and short, until the trades `short_rest_days` days after that day (`FlowBook.resting`, read back from the
  stored trades after a restart). Its place is filled at the next daily trades.
- **No stop, and no target on longs.** In the tests (`setups/README.md`) every stop from 10% to 50% did worse, on
  longs and on shorts, and so did targets on longs of up to 50%; targets of 100% and more made no clear difference.
  What bounds a loss is the size, the cut-back (a short is checked every minute, because a squeezed short is what can
  sink the account) and, for the account as a whole, the liquidation rule below.
- **The account** (`FlowBook`): one balance pays for every trade (cross margin). Worth: the paper money put in, what
  closed trades made, and each open trade at Hyperliquid's mark less its fee and funding so far. An opening puts
  `min_trade_usd` down and borrows the rest, or puts more down where the coin allows less leverage; it is refused
  when the least margin of the coin is not free. `lost()`: the account no longer covers half the least margin of what
  it holds, and everything closes as `liquidation`. Closed trades, pieces of a cut, fills, funding and equity samples
  go to the shared store under the variant `flow`; a trade has no stop, no R and no liquidation price. Every change
  is one store write made before the account in memory changes.
- **Refills** (`refill`): once the account is worth less than `refill_below_usd`, `refill_usd` of paper money is
  added, as often as it takes, and kept in kv `flow_refills` as `[time, dollars]`. Its open trades count, unlike in
  the books (`paper_refills`): this account closes its losers and lets its winners run for weeks, so its closed
  trades alone can look ruined while it is worth more than ever.
- **The days** (`DayArchive`): Binance's public hourly candle files, one a coin and a day, plus whole months for the
  past, need no key and answer from any region. The desk reads the finished day of every coin, and for a coin that
  has it whatever is missing since the month `min_age_days` back. Rows and the days known to be absent are kept in kv
  `flow_days:<coin>` for 95 days, so a restart asks for nothing twice. A coin with the day before but not this one is
  late: its file is not out yet.
- **The loop** (`FlowDesk.run`), two rounds side by side, an error in either logged and tried again:
  - `watch`, every minute: `markets()`; the last 24 hours' dollars noted once after midnight UTC; the guard (lost,
    delisted, a short whose profit is due or that is past its cut-back); a refill if the account needs one; the
    day's trades when they are due; funding once an hour, 30 s after the hour, each hour's rate paid once; an equity
    sample every 5 minutes.
  - `study`, every 20 minutes until the finished day is ranked: from 08:00 UTC on it asks for the day's files; once
    all are there, or from `hour_utc` on with at most 10% missing, it reads the funding of the coins that take part
    and ranks. A coin whose file is still missing keeps its place if it had one in the last 3 days. Funding that
    cannot be read is waited for in the same way: from `hour_utc` on at most 10% of the coins may be ranked without
    it, neutral on it. At a start and after days off the day before is read first, because only a coin whose day
    before is known can be noticed as late, and it is the day ranked until the newest one is out.
- **When it trades.** The ranking of day D is due at `hour_utc` (15:00 UTC, 7 AM Pacific) of day D+1. The first
  ranking after the account is created trades at once. Trades fill at the average price of Hyperliquid's live book for
  their size and pay `costs.taker_fee`. Before an opening the last price of day D on both venues must agree within
  10% (`same_coin`): a name can belong to two coins. A coin that cannot be opened (no margin, another coin's price,
  no book) is left out for the day and the next one takes its place; a close that fails is tried again every minute,
  and the day counts as traded (kv `flow_state`) only when every order went through. The orders are worked out from
  what the account holds at that moment, so a restart halfway repeats nothing.
- **When the numbers stop.** Trades overdue by 3 hours send one message; what is held stays. With no new ranking for
  `stale_days` days everything closes as `risk_off`; after a start the data gets two hours before that rule applies. An
  account that has never traded and has no ranking two hours after a start sends one message with the reason, and the
  heartbeat and the hourly report call its trades late.
- **Hyperliquid's limit** is 1,200 weight a minute for an address. The account paces itself at 500; the rest of the
  desk uses 300 to 400.
- **Names** (`contract`): Binance's contract is the name plus USDT; `kPEPE` is `1000PEPEUSDT`; `kNEIRO` and `kDOGS`
  are a thousand of `NEIROUSDT` and `DOGSUSDT`. Gold tokens (PAXG, XAUT) take no part: only crypto was tested.
- **The replay** (`research/flow_replay.py`) runs these same classes over every hour of the past. Only the venue, the
  files and the clock are stand-ins, so what it measures is the code that trades. It replays every perp Binance ever
  listed since 2021, Hyperliquid's own list as it stood each day since August 2023, and with `--older` Binance's spot
  coins of 2018 to 2020. The ideas behind the rules were tested from July 2020 on, so the report gives the months
  before that day a line of their own: nobody had looked at them. Its docstring names the differences from live
  trading.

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
  base took that it refused versus the trades only it took. `swing` and `swing1h` share no entry with base
  and each is judged on its own record alone.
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

- `tests/test_perps_explain.py` covers explain.py and journal.py (6.22): the entry text (score parts, bias,
  the leverage rung's reason: 25x for a BTC 1% stop where the cap allows, SOL capped at 20x, a wide stop
  dropping to 10x, a stop past half way to liquidation), every exit kind with $, R and a lesson, the skip
  lines, repeats and roll-ups, waiting orders that expire or are cancelled, the Telegram cap, the day files
  with retention and the size guard, the engine writing them, the backtest's `journal.md` with unchanged
  results, `perps journal`, and one golden entry and exit word for word.
- `tests/test_perps_<module>.py` per module. pytest only, no network (`httpx.MockTransport`, injected
  WebSocket `connect`, injected clocks and sleeps), `tmp_path` for every file, nothing written under the
  repository's `data/`. Deterministic and fast (the whole perps suite in seconds).
- The "follow the buyers" account (6.23): `tests/test_perps_flow.py` (rules), `test_perps_flow_book.py`,
  `test_perps_flow_data.py`, `test_perps_flow_desk.py` (the loop against a made-up venue: due times, late files,
  restarts halfway, refused coins, squeezes, liquidation, funding once an hour), `test_perps_flow_text.py`, and
  `tests/test_flow_replay.py` for the replay.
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
  same decisions for the same bars, including the same 1w `TrendState` from 800 seeded daily bars. Both
  paths decide as of the boundary (`now = tf_end`, 6.18 step 5, 6.21), so the test also checks that later
  bars never change an earlier Snapshot or Setup, and that a decision bar whose last minute had no trades
  closes at its boundary in both paths (live when the hub's backfill confirms the minute empty, after the
  boundary's batch) and is decided in a batch of its own with the same result as of the end of its bar.
- Revision 2.1 cases: the cost floor widens a tight 15m stop instead of rejecting it (and `plan_trade`
  then passes the cost check at the default costs); the fill-time widening and the retest-low stop; a
  replayed 1m bar and a replayed funding settlement change nothing (`checked_t`, `funding_ts`); a late bar
  takes a stop with the stop in force when its minute began (the current stop until revision 2.5), takes
  no partial and never raises `high_water`; a retest limit with `expires_at <= T` never fills at T in a
  backtest; fixed windows block entries but never move or close a position; `upcoming` returns None (never
  `[]`) when stale and `[]` when fresh and empty; a missing event state fails closed; a foreign or
  other-version store raises `StoreError` without being altered; `volume_z` scores the 15 minutes that end
  at the decision; the signed extension does not penalise a long below the VWAP; `max_hold_trailing_h`
  applies only to proven positions; a close for a vanished position is dropped and a duplicate close
  ignored.
- Revision 2.2 cases: a `trend_flip` stop at or beyond the entry sets `trail_active`, so the position
  earns the proven hold (12 hours in base), while a flip that only tightens a losing stop does not (out at
  4 hours); funding that uses up the margin is saved with its liquidation in one transaction, so a failed
  write saves nothing, leaves the position open and unpaid with its `funding_ts` unchanged, and the
  replayed settlement settles once (with a fake store and with the real file); a Binance HTTP 403, from
  REST or a handshake, is the WAF rate limit, waiting the `Retry-After` it sent (delay-seconds, or an
  HTTP-date measured against `Date`) or else 120 s, unless its body names the region, which is `Blocked`
  (the code since the live check; this file said never until revision 2.5); `resample(seeded_5m, "10m",
  until=U)` keeps the last 10m period before the seam although its last 5m bar is not out yet;
  `target_levels` counts only bars closed by the trigger bar's open (the 15m and 1h bars that close with
  it never lend it its own wick, and a forming bar from after now is never read); `FeedStatus.symbol`
  survives the round trip: the store keeps one row per source, kind and symbol, the hub names each trades
  row by its symbol with no prefix in the detail, and every other row has symbol "".
- Revision 2.4 cases: `closed(..., until=)` takes the tail of the bars closed by then, and a bar or a gap
  stored after a decision's time never changes that decision's Snapshot; `clear_gap` closes, and returns,
  a derived period whose last minutes it confirms empty, but never one with a minute still forming or
  unaccounted for; the volume baseline scores a slot only against earlier days; `readiness(..., now=)`
  judges only the bars closed by then; `exit_inputs(..., pcfg=)` reads the 1h trend with the settings' EMA
  pair; the volume reason names the weekday and time in the Strategy's `tz`, and a zone it cannot read is
  refused; only the prior day's high and low, the Asia range and the latest confirmed 15m swing are
  reclaim levels; at 00:00 on a Monday, and on a Monday that is the 1st, `target_levels` never reads the
  day that opens then, and a decision computed after midnight reads the same opens as on time;
  `stale_after_s.liquidations` is refused; the desk cuts each readiness item to 32 characters;
  `Book.close` takes only `end_of_data`, `risk_off` and `manual`, fills at the price moved against the
  position and refuses an unusable price or time; `cancel_entries` journals each waiting entry and keeps
  the waiting closes (and, since revision 2.5, frees the ids for a safety code such as `event`, keeping
  them used for any other); a safety skip is journaled but leaves the level free, and the used sentence
  names the earlier outcome and its local time; the decision plan is sized from the snapshot price; a fill
  runs the gate again with the book's other waiting entries; a close that fills inside an event window
  pays the event slippage; a used id stamped more than 300 s ahead is corrupt and pruned, a row saved as
  the time alone still loads, and an entry that never fills keeps its id used with its row naming the
  skip; `ShadowBook.fill_pending`, `on_bar_1m`, `on_late_bar` and `settle_funding` return the outcomes
  they record; and the end-to-end replay, and both paths of the live/backtest parity test, cancel the
  waiting entries in every blackout minute before that minute's fills (live as the minute begins, before
  that boundary's decision run; the backtest in step 1b, after the boundary was decided at the end of the
  minute before), and collect what `ShadowBook.fill_pending` returns.
- Revision 2.5 cases: a config that still sets `blocked_retry_hours` is refused; `news.rss_poll_s`
  ships as 300 and `polymarket.url` as the keyset list, and the unknown-age gap stays 30 minutes with
  5-minute polls but widens to 40 with 20-minute polls; `calendar_until()` is the end of the covered days
  while the calendar is fresh and None when it is not, was never fetched, or the stored end is missing or
  unreadable; the desk says `Nothing high-impact` `before Mon Dec 21 21:00 PST` when the calendar ends
  within 7 days, `in the next 7 days` when it reaches past them, `New week's calendar not published yet`
  past its days with no other source, and still uses the heartbeat's event past its days; on Bybit and
  OKX alike a 403 is `Blocked` only when its body names the region, with and without a body and with both
  websockets APIs (a WAF page is a `FeedError` the hub retries), and a proxy's 403 stays a `FeedError`
  even with a body that names a country; an event cancel frees the trigger id, and every safety code
  does, while any other code keeps it (in the book tests, in the end-to-end replay on a twin book, and on
  both paths of the parity test); a queued entry reads "already queued an entry at this level at ..."
  until it fills and "already traded this level at ..." after, each outcome keeps its own time, a row
  still `queued` after a restart keeps the level used, and a row without `at` reads its `ts`;
  `ShadowBook.fill_pending` takes `in_event` by keyword only and a shadow close inside a release window
  pays the event slippage, at a trade or at the next bar's open; `Book.close` refuses a `ts` before the
  position opened and keeps the waiting close; a fill whose gate or broker raises is journaled as skip
  `shutdown` with the error's type and the first 200 characters of its text before the error goes on,
  while a cancellation is not caught; a late bar is checked against the stop in force when its minute
  began (no spurious close before a trail, the first stop's own reason through it, the trailed stop from
  the minute the move took effect), the history keeps its newest 64 rows and a minute before them fills
  nothing, a position saved before the history existed reads an unmoved stop as the initial one and a
  moved one as unknown, a history that cannot be trusted fills nothing, and the real store keeps `stops`
  through a restart.
- Revision 2.6 (`tests/test_perps_timing.py`, with spies for the books, the shadow run and the strategy,
  and the real BarStore, features and decide_all): the minute that closes a decision bar and its boundary
  for 1m, 5m and 15m, and each timeframe deciding only at its own boundaries; boundaries over the 25-hour
  Los Angeles fall-back day; freshness, settlements on the hour and the event-state helpers; a minute's
  order (funding placed on the hour, expiries, the blackout cancel, every book's fill then the shadow's
  with the same `in_event`, then the bar with the state at its end) and a 15m rearm before the exits of
  the bar that closed it; cancels in every blackout minute, a missing state included, and at the right UTC
  minute on either side of a New York DST change; live, a late batch decided before the fill, tick, mark,
  settlement and minute turn that came after the boundary, and inputs (ctx, book, last trade, liquidation
  sources) as of the boundary where features.py alone would read later samples; a bar not closed while
  fresh journaled `replayed` and never decided later; a backtest's cleared bar in its own batch and a lost
  one journaled at the boundary; a boundary decided at once when every bar is in; the bounded queue; late
  bars; the restart replay; `risk_off`, the end of data and a shutdown. The parity test drives both paths
  through the Sequencer, and its live path now delivers a boundary minute's first trade before the
  decision run, so BTC's and ETH's 14:10 fills wait for SOL's late batch; the end-to-end replay drives its
  main, reference and twin desks through their own Sequencers.
- No test is marked `xfail`: the 41 cases once kept as strict expected failures now pass as regular
  tests.

## 9. Deployment

- `requirements.txt` adds `matplotlib`, `tzdata`, `defusedxml` (done), and since revision 2.5 needs
  `websockets>=14`: a refused handshake then carries its body, which the region-block check of Bybit,
  OKX and Binance reads (6.14).
- The Dockerfile takes `ARG GIT_SHA` into `ENV CTMC_VERSION`; the workflow passes the commit (done).
- The VM's compose file gains a `perps` service (`python -m ctmc perps run`, same data volume,
  `restart: unless-stopped`, SIGINT stop, log limits, `mem_limit: 350m` on the 1 GiB VM). The hourly
  `checkin` service keeps its command and now sends the desk report.
  As built: the service ships as `deploy/docker-compose.perps.example.yml`, a secret-free example of the VM's
  compose file (the runner and the check-in exactly as `deploy/docker-compose.yml` has them, plus `perps` with
  `env_file: ctmc.env`, `./data:/app/data`, `restart: unless-stopped`, `stop_signal: SIGINT`,
  `stop_grace_period: 45s`, json-file logs of 3 x 10 MB and `mem_limit: 350m`, which plain `docker compose`
  honours); secrets stay in `ctmc.env` on the VM. `deploy/docker-compose.yml` is unchanged apart from a comment
  pointing at the example. The deploy workflow copies `deploy/docker-compose.yml` over the VM's file and runs
  `up -d --remove-orphans`, so a `perps` service added only on the VM is removed by the next deploy unless it
  is also listed in `deploy/docker-compose.yml` (or the workflow stops copying the file); `docs/PERPS.md` says so.
  Deploying new code to the VM is the owner's Run workflow step.
- If an earlier out-of-band tester left a `data/perps.sqlite` on the VM, the engine refuses it
  (`StoreError`, 6.12); move it aside before the first start.
- Keep `data/` on the VM's local disk (WAL needs shared memory; never Azure Files).
- Before the first deploy, check from the VM which venues answer (`perps status --probe`); a US region
  normally reaches Hyperliquid only. As built: `docker compose run --rm --no-deps runner python -m ctmc perps
  status --probe` once an image with the CLI is on the VM (6.21 CLI).
- Before the first start, check the VM's `config.yaml` (it is not in git): delete
  `stale_after_s.liquidations` and `blocked_retry_hours` if either is still set, since both are refused
  as unknown settings (section 4) and the engine would not start. As built: every `perps` command validates
  the config first and prints the refused setting's name, so `perps status` shows the problem without
  starting the desk.
- The operator guide is `docs/PERPS.md` (what the desk does, running it locally and on the VM, these checks,
  downloads and backtests off the VM, parity, compare, reading the desk and `perps status`, troubleshooting);
  README's "Perps paper desk" section links it.
