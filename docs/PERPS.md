# Perps paper desk: operator guide

The perps desk watches 16 perpetual futures around the clock (BTC, ETH, SOL, DOGE, kPEPE, WIF, FARTCOIN, TRUMP,
HYPE, ZEC, XRP, NEAR, PUMP, ENA, ONDO and WLD, chosen from Hyperliquid's busiest) and trades them, long and short, **on paper only**. The shipped settings are set to collect trades:

- **1-minute decisions.** Every closed 1m candle is checked for a long or a short. The trend comes mostly from
  the 15m, 5m and 1m candles; 1h and 4h only zoom out (`strategy.trend_weights`).
- **Wicks and volume.** A level that is swept and thrown back with a long wick on 1.5x normal volume is a trade
  by itself (`strategy.reclaim_wick`), and the latest 5m swing counts as such a level.
- **Memes follow their coin.** WIF, FARTCOIN, TRUMP and PUMP are read together with SOL, kPEPE with ETH and DOGE with
  BTC (`strategy.leaders`): 40% of a meme's trend is its leader's trend, and a hard five-minute move in the
  leader blocks meme trades the other way.
- **$100 a trade.** Every trade posts $100 of paper margin, with a planned loss of at most $15. A book that falls
  under $850 gets another $1,000 of paper money (`risk.refill_below_usd`). The report lists refills separately
  and never counts them as profit.
- **Easy entry.** Score 45, 1.0R of room, breakouts allowed in a range, and unknown taker flow does not block.
- **Two long-hold books beside it.** The `swing` book trades 4-hour breakouts and holds them for days to months
  behind a far trailing stop. The `swing1h` book trades the same rule on 1-hour candles: more trades, held for
  days. Each has its own $1,000 paper account ([The long-hold books](#the-long-hold-books)).
- **An account that follows the buyers.** Once a day, with its own $2,500, it ranks the 100 most traded coins, buys the
  ten whose buyers push hardest and shorts the ten whose sellers do
  ([The "follow the buyers" account](#the-follow-the-buyers-account)).

The short-term books gather data; they have not shown a profit, and trading that often also pays far more in fees.
What every version made, on the VM and in the tests, is in [`setups/README.md`](../setups/README.md).

The hourly Telegram message is the chart, then a short text: the running setup, since when it runs and what it has
made, base equity, open positions, the last hour's closes, the open trades of the long-hold books and of the buyers'
account, and the hour's eight biggest movers. Several books trade the same signals in separate simulated accounts,
each differing from `base` in one setting, so a difference in results has one cause. A shadow run follows every setup,
taken or not, so each filter's value can be measured. It follows up to 500 at once to their end; while it is
full a new setup is left out and counted, never an open one dropped. A backtester replays history through the same code, and the
hourly Telegram desk report (the `checkin` service) shows the results.

Nothing in it can lose real money: it signs, sends or holds no order and reads no wallet or exchange key.
`python -m ctmc perps run` refuses `--live`, and the engine also refuses to start when `CTMC_PERPS_LIVE` is
set. Every fill is a simulation priced from public trades.

The design contract is [PERPS_SPEC.md](PERPS_SPEC.md). This page is how to run it.

## Commands

All commands are `python -m ctmc perps <command>`. Dates are UTC; `--end` is exclusive (the midnight after
the last day), so `--start 2025-01-01 --end 2025-02-01` is January. `--config FILE` (default `config.yaml`)
picks the settings file; `--data-dir DIR` (default `data`) picks where the desk's files live.

| Command | What it does |
|---|---|
| `perps run [--minutes N] [--data-dir DIR] [--no-alerts]` | The 24/7 paper desk. One runner per data directory (`perps-runner.sqlite` lock). `--minutes` stops it after N minutes (a smoke run). Ctrl+C or SIGTERM stops it cleanly. |
| `perps status [--probe] [--timeout S]` | Heartbeat, books, market, feeds, open positions, parity, from the store (read-only). `--probe` asks every configured venue once from this machine. |
| `perps report [--days N] [--start T] [--end T]` | Each book's results over the last N days (default 30), R first, then the Telegram books day by day, plus how the losers ended. `--start` and `--end` (UTC) give the live record of one setup. |
| `perps download --symbols BTC,ETH,SOL --start D --end D --dest DIR [--warmup-days N]` | Binance USD-M history from data.binance.vision for a backtest, checksum-verified, resumable. |
| `perps backtest --data DIR --start D --end D [--books a,b] [--symbols ...] [--out DIR] [--check] [--force]` | History through the live code; writes `summary.json`, `report.md`, `equity.png` and `journal.md` (every entry and exit explained); prints the losers-by-exit table. |
| `perps parity [--days N]` | Replays what the desk stored over the last N days (default 7) and diffs the decisions; writes `data/perps-parity.json` for the desk report. |
| `perps compare --mine FILE [--days N] [--tz ZONE]` | Your own exported trades beside the books, in the terminal only. |
| `perps journal [--days N] [--book NAME] [--data-dir DIR]` | The explained journal: why each paper entry, exit, skip and waiting order happened (default today; `--book` shows one book). |

Files under the data directory: `perps.sqlite` (positions, trades, decisions, bars, health),
`perps-intel.sqlite` (news, calendar, Polymarket), `perps-runner.sqlite` (the lock),
`perps-parity.json` (the last parity result), `perps-journal/YYYY-MM-DD.md` and `.jsonl` (the explained
journal, one pair per Pacific day, kept 90 days), `perps-archive/before-<value>/perps.sqlite` (the record a setup
that started fresh put away: `fresh_start` under [Trading setups](#trading-setups-now-and-before)).

## Run it locally

```sh
pip install -r requirements.txt
python -m ctmc perps status --probe                 # which venues answer from here
python -m ctmc perps run --minutes 10 --data-dir /tmp/perps-smoke --no-alerts
python -m ctmc perps status --data-dir /tmp/perps-smoke
```

The smoke run seeds history from the venue's REST API, replays the gap since 00:00 UTC yesterday, then
streams live trades. Ten minutes is enough to see the heartbeat, the feeds and the readiness list; it is not
long enough for a trade (the 1w trend alone needs about 105 daily bars, which the seed provides, and the
volume baseline needs 5 days of 5-minute samples per slot, which the seed also provides when the venue
serves them). Telegram alerts need `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_ID` and `TELEGRAM_CHAT_ID` in the
environment or in `.env`; `--no-alerts` turns them off.

## Run it on the VM

The VM runs the image built by the GitHub Actions workflow. **Deploying new code to the VM is the owner's
step**: Actions tab, *Test, build and deploy to Azure*, **Run workflow**. Nothing in this repository
deploys by itself. A deploy writes the VM's own numbers into the workflow's log. Before the restart, the step
*Print the replaced setup's paper results* prints the replaced setup's results from its deploy to this one and the
last 30 days; after it, *Print what runs now* prints the new engine's status once it beats. A job after the deploy
then waits for the buyers' account to hold trades and prints them.

### Before the first start (spec section 9, engine requirements 9, 10 and 16)

1. **Probe the venues from the VM** (requirement 9). After a deploy that carries this code:

   ```sh
   cd /opt/ctmc
   docker compose run --rm --no-deps runner python -m ctmc perps status --probe
   ```

   Read the lines: Binance normally answers `HTTP 451` (refused for this region) from a US region, so the
   desk uses Hyperliquid for bars; OKX must connect on `ws.okx.com:443`; Bybit's handshake should connect
   (a 403 whose body names the region turns Bybit off for the run, any other 403 is retried). A liquidation
   stream that connects but sends nothing during the probe is normal in a calm market. A blocked venue stays
   off for the whole run; there is no retry setting.
2. **Check the VM's `config.yaml`** (requirement 16). It ships inside the image; if you override it on the
   VM, make sure the `perps:` section does not set `stale_after_s.liquidations` or `blocked_retry_hours`.
   Both were removed and are refused as unknown settings, and the desk would not start.
   `python -m ctmc perps status` prints the refusal with the setting's name.
3. **Move an old store aside.** If an earlier tester left a `data/perps.sqlite` from another schema
   version, the engine refuses it (`StoreError`, nothing is changed). Rename it before the first start.
4. **Keep `data/` on the VM's local disk.** SQLite's WAL needs shared memory; never Azure Files.
5. Requirement 10 (a day of Binance metrics samples beside `/futures/data/openInterestHist`, to settle when
   an open-interest row becomes known) needs a machine Binance answers, not the VM. Until it is done the
   backtester assumes a row is known 300 s after its stamp.

### Add the perps service

`deploy/docker-compose.perps.example.yml` is a secret-free example of the VM's compose file with a `perps`
service added: `python -m ctmc perps run`, the same image and `./data` volume, `env_file: ctmc.env`,
`restart: unless-stopped`, `stop_signal: SIGINT` with a 45 s grace period, json-file log rotation and
`mem_limit: 350m` (plain `docker compose` honours it; the VM also runs the meme runner and the check-in).
Secrets stay in `ctmc.env` on the VM; the compose file holds none.

```sh
cd /opt/ctmc
# copy the perps service from the example into docker-compose.yml, then:
docker compose up -d perps
docker compose logs -f perps          # "replayed N min after restart (venue hyperliquid, ...)"
docker compose exec perps python -m ctmc perps status
```

**Heads-up about deploys.** The current workflow copies `deploy/docker-compose.yml` from the repository
over `/opt/ctmc/docker-compose.yml` and runs `docker compose up -d --remove-orphans`. A `perps` service
that exists only in the VM's copy is therefore removed by the next **Run workflow**. Before the next
deploy, either add the `perps` service to `deploy/docker-compose.yml` in the repository, or change the
workflow so it stops copying the compose file. Until then, re-add the service after each deploy.

The hourly `checkin` service already sends the desk report; it reads the perps heartbeat, the books and
the parity file and needs no change.

## Backtests (off the VM)

Backtests stream their data, but a year of three symbols with every book takes one and a half to two hours
and about 130-150 MB. They run off the VM: `perps backtest` refuses a machine with less memory than
`backtest.min_mem_gib` (2 GiB) unless `--force`, and then runs at the lowest priority (`nice 19`). Never run
one inside the perps container.

```sh
# 1. download (checksum-verified; run again to resume or retry)
python -m ctmc perps download --symbols BTC,ETH,SOL --start 2024-01-01 --end 2025-01-01 --dest ~/ctmc-history

# 2. backtest, with the losers-by-exit table printed at the end
python -m ctmc perps backtest --data ~/ctmc-history --start 2024-01-01 --end 2025-01-01 \
    --out ~/ctmc-backtests/2024 --check
```

The download covers the replayed days plus their lead-in: 1m bars from two days before the start, 5m to 4h
bars for `backtest.warmup_days` (60) before it, 1d bars for 1700 days (for the 1w and 1M trends) and the
open-interest metrics and funding rates. Files not published yet, and files from before a symbol was
listed, come back as "not published" (HTTP 404); nothing is guessed. Keep the history folder outside the
repository.

The report folder defaults to `data/private/backtest-START-END` (git-ignored). `report.md` gives each book
R first with its interval, dollars, the verdict, whether the edge is at least twice the costs, the result at
1.5x and 2x slippage, and "How the losers ended": per book and per symbol, losers that hit a stop
(initial, breakeven, trail or trend flip), that were liquidated, and that closed another way. `--books
base,loose` shortens a run; `--check` asserts at every decision that nothing from after its time was read.

Results are evidence about Binance, not Hyperliquid paper, until a few months of live data exist (spec
section 7); keep the latest six months out of any tuning.

## Parity

`perps parity --days 7` copies `data/perps.sqlite` read-only, replays the stored 1m bars, ctx samples and
funding through the backtester and compares its decisions with the live journal. It writes
`data/perps-parity.json`, which the desk report shows. Until the store holds enough history to seed every
timeframe it answers `insufficient_seeds` with what is missing, never a misleading agreement rate. On the
VM: `docker compose exec perps python -m ctmc perps parity`.

## Compare your own trades

`perps compare --mine ~/exports/trades.csv --days 30` reads a CSV export from an exchange in place and
prints, for you and for each book: trades, win rate, average win and loss, profit factor, average hold,
losses split into stop-outs and liquidations (when the export has a close type or reason column) and P&L by
Pacific hour. Columns are matched case-insensitively with common aliases (open/close time, symbol, side,
entry, exit, size or notional, leverage, realized PnL, fees, close type). Times without a zone are read as
UTC unless `--tz` says otherwise. Your P&L is the export's realized PnL as written (exchanges differ on
whether fees are already off); the books' is after fees, slippage and funding.

The file is only read: it is never copied into the database, the repository or a log. A path inside the
repository is refused unless it is under `data/private/` (git-ignored).

## Reading the journal

Every paper decision is written down in plain English, good or bad, so each one is a lesson: why a setup
was taken and how it was sized, why a position closed and what that teaches, why a setup was skipped, and
why a waiting order never filled. Nothing here is a real order.

- **Where**: `data/perps-journal/YYYY-MM-DD.md` on the VM (one file per Pacific day, newest at the bottom),
  with a `.jsonl` twin of the same entries for tools; `python -m ctmc perps journal` prints today's
  (`--days 3` for more, `--book loose` for one book); on the VM, `docker compose exec perps python -m ctmc
  perps journal`. Files older than 90 days are deleted once a day, and a day file stops taking skip lines
  at 16 MB, so the volume cannot fill the disk.
- **Telegram**: each open and close of a book in `alerts.trade_books` (base, swing and swing1h) is one line. The plain-English
  why stays in the journal. `perps.alerts.explain: true` puts the short explanation back under the ping.
- **Backtests**: `journal.md` in the report folder holds the same explanations for every book of the run,
  plus an hourly roll-up of the skips and the run's skip totals by code.

What each part means:

- **R** is the planned loss of the trade, fees and slippage included: what you lose if the first stop
  fills. -1R is the full planned loss; +2R is twice the risk won. Books are compared in R first because
  leverage changes dollars, not R.
- **Signals**: the score (0 to 100) and its six parts out of their weights, then the inputs behind them
  (higher-timeframe bias, regime, how far price already ran past the 24h VWAP in hourly ATRs, volume
  against the same 15 minutes on earlier days, taker share, open interest, funding).
- **Reasoning**: the trigger, the trend check, the regime, the score against the book's minimum, the room to
  the next level against the book's minimum R, any warning a looser book ignores, and the portfolio checks.
- **Size**: where the stop sits and the rule that put it there, whether the book had to move it out to its
  floor, the liquidation price and how far toward it the stop sits (at most half way is allowed), the
  leverage and why every higher rung was skipped (the planned loss would pass the cap, the stop would sit
  past half way to liquidation, or the venue's limit: SOL tops out at 20x), margin, notional and the
  planned loss.
- **Exit**: what closed it, how the stop moved before that (initial, breakeven, trail), prices, hold time,
  the result after fees and funding in $ and R, the best and worst excursion, and **what this teaches**: a
  fixed rule applied to the numbers (for example "breakouts against a ranging regime failed here" for a fast
  stop on a breakout taken in a range, or how much of its peak a trailing stop gave back). One trade
  proves nothing; judge a book after 100 trades.
- **SKIP** lines: one per setup, the books grouped by the reason they skipped it, with the reason's meaning
  and the numbers behind it, and the books that queued an entry. **SKIPS this hour** counts every skip by
  code. **ORDER ENDED**: a waiting entry that expired, was cancelled for an economic-release window, or
  could no longer be placed at the fill price.

An example (made up), as it appears in the file. The entry:

```text
### Wed Dec 16 09:35 PST · ENTRY LONG BTC breakout · base · 20x

- **Signals**: score 72.4 (trend 24.6/30, setup 20.0/25, flow 12.9/15, participation 7.8/10, positioning 7.0/10, context 10.0/10); bias +0.82, regime trend, extension +0.90 ATR(1h) past the 24h VWAP in the trade's direction, volume z +1.40, taker buys 58% (15m), OI +1.20%/1h, funding +0.0040%/8h, spread 0.002%.
- **Setup reasons**: Higher timeframes up: 1w ▲ 1d ▲ 4h ▲ 1h ▲ 15m ▲ (bias +0.82) · 5m closed above yesterday's high 98,450 on 1.7x volume · Buyers took 58% of taker volume over 15m, CVD agrees · Volume +1.4σ for a Wednesday 09:35 PT; 5m bar 1.7x the 20-bar average · OI +1.2% in 1h with price up: new longs · Funding +0.004%/8h: not crowded · Trending (ADX 27) · 3.1R of room to 100,350.
- **Reasoning**: The 5m bar closed above yesterday's high at 98,450 on a rising bar: a breakout long. The higher timeframes lean up (bias +0.82; a long needs +0.40 or more), so the long goes with the trend. The market read as trending at the decision. The score 72.4 cleared this book's minimum of 60. Room to last week's high at 100,350: 3.0R (this book needs 2R). The portfolio checks passed at the fill: open positions, same-direction count, cluster risk, daily loss, cooldown and losing streak.
- **Size**: Entry 98,645: a market order at the first trade after the decision, with modelled slippage; it filled 3 s after the decision. Stop 98,068, 0.58% from the fill: the tighter of half an ATR(15m) below the broken level and just below the latest 15m swing low (15m basis). The setup's own stop (0.56% from the decision price) already cleared the book's floor (never closer than 0.25% (min_stop_pct), 1 ATR(15m), 0.55% (where fees and slippage stay under 25% of the loss)). Liquidation 94,899, 3.80% away at 20x: the stop sits 15% of the way there (the rule allows at most 50%). Leverage 20x. 25x: skipped, the planned loss would be $18.36, over the $15.00 cap; 20x: chosen, the highest rung where the planned loss ($14.69) fits the $15.00 cap and the stop is 15% of the way to liquidation. Margin $100.00, notional $2,000.00 (0.0202748 BTC). Planned loss $14.69 if the stop fills = 1R here, fees ($1.99) and stop slippage included; modelled costs $3.41 (23% of R). Target 100,350 (last week's high): about $34.57 before costs if reached; exits follow the book's breakeven and trail rules. Management: breakeven at 1.5R, trail from 1R, max hold 4 h (or 12 h once proven).
- R is the planned loss of the trade (fees and slippage included); -1R means the full planned loss.
```

and, 1h41m later, its exit:

```text
### Wed Dec 16 11:16 PST · EXIT BTC long · base · the trailing stop was hit · +$15.13 (+1.03R)

- **What happened**: the trailing stop was hit at 99,540 (filled 99,490, $1.01 of slippage on this size). State before the exit: breakeven reached, trail active.
- **Stop path**: 09:35 PST 98,068 (initial) → 10:12 PST 98,705 (trail) → … 12 more moves … → 10:30 PST 99,093 (breakeven) → … 15 more moves … → 10:53 PST 99,460 (trail) → 10:54 PST 99,492 (trail) → 10:55 PST 99,519 (trail) → 10:56 PST 99,540 (trail).
- **Prices**: in 98,645, out 99,490, held 1h41m.
- **Result**: +$15.13 = +1.03R after fees $2.01 and funding $0.00 (price move +$17.14; 1R = $14.69); outcome win.
- **Excursion**: best +2.49R, worst -0.08R before the exit (on price, before costs).
- **What this teaches**: The trail let back 1.46R of a +2.49R peak (the peak is on price, before costs). This book trails 3 ATR(15m) behind the best price, so a pullback that size ends the trade. One trade proves nothing; see the book's record after 100 trades.
- R is the planned loss of the trade (fees and slippage included); -1R means the full planned loss.
```

A note on 25x: the shipped config.yaml uses the ladder 25/20/10/5/3 on $100 of margin per trade with a $15
planned loss, so 25x ($2,500 notional) fits stops up to about 0.45% from the fill, 20x ($2,000) up to about
0.6%, and 10x ($1,000) up to about 1.3%; wider stops take 5x or 3x (SOL tops out at 20x on Hyperliquid, WIF and FARTCOIN at 5x). The planned loss stays
at the cap and the stop sits at most half way to liquidation. The journal's ladder line says which rung
was taken and why for every entry.

## Trading setups, now and before

The setup trading now lives in `config.yaml`: first stops at least three 15m ATRs away, a trailing stop six ATRs
behind the best price once a trade is up 1.5R, winners held up to four days, up to two re-entries in a row after a
stop-out while the trend still holds, and only entries with a score of 60 and a clear trend. Every setup it replaced is in [`setups/`](../setups/README.md) with
its settings, dates and results, and can be run again on GitHub.

Four settings at the top of `perps:` say what runs:

- `setup` is the name of these settings. The bot remembers since when it has traded under that name, and the hourly
  text opens with it. A new name starts a new count; a restart or new code under the same name does not:

  ```text
  Setup 08 · With the trend
  Since Sun Dec 27 11:20 PST · version 1a2b3c4
  All books so far -$41.20 · today +$12.75 · 1 of 3 days up
  ```

  "So far" is what the accounts of the Telegram books made together since the setup started, open trades counted
  and added paper money left out. A day is up when they ended it higher than they began it.
- `open_books` lists the books that may open trades. It is not set, so every book may. With
  `open_books: [swing, swing1h]` only the long holds open new ones: the other books finish the trades they still
  hold, with the same stops and exits, and the hourly text and the picture put the long holds first. `[]` pauses
  every book that way.
- `guides` names the book another book follows. `guides: {base: swing}` lets the `base` book take a long or a
  short only on the side the `swing` book holds in that coin at that minute. If `swing` has no trade in the coin,
  or one the other way, the setup is skipped with the reason `guide`; the same goes for a way back in after a
  stop-out. A trade that is already open keeps its own stops and exits when `swing` closes. A book that is
  followed follows none. Setup 08 switched it on for `base` alone: the other short-term books keep taking every
  setup, so their record of all trades grows on.
- `fresh_start` lets a setup begin from a clean record. Its value is a short word in quotes, `"08"` for setup 08.
  Once, at the first start under a new value, the desk copies everything it has recorded to
  `data/perps-archive/before-08/perps.sqlite`, checks the copy, and then empties the accounts: the closed trades,
  the open trades (paper positions, closed nowhere), the equity curves, the funding paid, the decisions and the
  notes the desk kept about itself. Every book is back at its starting money ($1,000) and the buyers' account at
  its own ($2,500), with no gain and no loss, and "So far" counts from that minute. What the market left stays:
  the candles, the open-interest samples, the funding the venues settled and the buyers' account's day files. So
  the desk trades on at once and loads no history again. The long-hold books start without trades, like every
  account, so a book that follows one (`guides`) takes nothing until that book has opened some.

  A restart or a deploy under the same value does nothing. A new value does it again, into a folder of its own; a
  folder that exists is never written over (the next one is `before-08-2`). If the copy cannot be made or does
  not check out, for example with too little disk, nothing is emptied: the desk trades on with the accounts as
  they were, `perps status` says `Fresh start 08: NOT MADE` with the reason, and the next start tries again.
  Not set, nothing is put away. The record put away reads with the ordinary commands, on the VM:

  ```sh
  cd /opt/ctmc
  docker compose exec -T checkin python -m ctmc perps report --data-dir data/perps-archive/before-08 --days 30
  ```

  `perps status` names the last fresh start and its folder right under its `Store:` line. The explained journal's
  day files stay where they are.

## The long-hold books

Two books are built to hold a trade for days to months: `swing` on 4-hour candles and `swing1h` on 1-hour
candles. They trade one rule at two speeds. Each has its own $1,000 of paper money and its own rules, pinned in
`ctmc/perps/config.py`, so retuning the intraday books in `config.yaml` never changes them
(`variants: {swing: {...}}` and `variants: {swing1h: {...}}` there still can).

| | `swing` (4-hour candles) | `swing1h` (1-hour candles) |
|---|---|---|
| Entry | A 4-hour candle closes above the highest high of the 30 candles before it (long), or below their lowest low (short). | A 1-hour candle closes beyond the high or low of the 120 candles before it: the same five days. |
| Stop | Three 4h ATRs from the price: about 8% away on a typical trade. | Three 1h ATRs from the price: about 4% away. |
| Size | $100 of margin at the highest of 10x, 8x, 6x, 5x, 4x, 3x, 2.5x, 2x, 1.5x, 1.2x and 1x that keeps the planned loss within $20. A far stop means low leverage: 2x is typical. | The same ladder and the same $20. A nearer stop allows more leverage: 4x is typical. |
| Exit | Only the trailing stop, ten 4h ATRs behind the best price. | Only the trailing stop, ten 1h ATRs behind the best price. |
| Hold | Days to months: 8 days is typical. | Days: 2 days is typical, a month at most so far. |
| Limits | 8 trades at once, one per coin. | The same, in its own account. |

In both: every breakout is taken, with or against the bigger trend. There is no profit target, no move to
breakeven, no time limit and no exit before news or on a trend flip. There is no cooldown, no re-entry and no
losing-streak pause: the next breakout is the way back in. The two books do not share money or slots, so a
coin can be held in both at once.

What still stops an entry: a stale or incomplete feed, a coin without enough history, the pause around scheduled
US releases, a liquidation cascade, a stop too wide even for 1x (about 20% away), a trade already open on that
coin in that book, and a full book. A signal refused for the feed, the history, the release pause or a cascade
is tried again every minute for five minutes after the candle's close; one refused for another reason is dropped.

In Telegram their trades read like the others, with the book's title (`Long holds` is `swing`, `Long holds 1h` is
`swing1h`) and long holds in days:

```text
🟢 LONG SOL 2x · Long holds · entry 150.03 · stop 137.59 (-$16.86) · liq 76.94
✅ CLOSED SOL long · Long holds · +$52.27 (+3.1R) · trailing stop · held 12d 4h
🟢 LONG ETH 4x · Long holds 1h · entry 3,400.80 · stop 3,262.10 (-$17.52) · liq 2,570.00
```

and the hourly text has a block for each:

```text
Long holds · equity $1,068.13 · 2 open · closed so far +$12.40
🟢 SOL long 2x · +$52.08 · open 5d 3h · stop 171.20
🔴 ETH short 1.5x · +$3.65 · open 9h10m · stop 3,941.00

Long holds 1h · equity $1,002.74 · 1 open · closed so far -$8.50
🟢 ETH long 4x · +$11.24 · open 26h00m · stop 3,290.00
```

Expect about a dozen trades a month from `swing` and about forty from `swing1h`, most of them small losses, and
the profit from a few long runs. The studies behind the rules, with their numbers and their limits, are in
[`setups/README.md`](../setups/README.md).

## The "follow the buyers" account

A paper account of its own beside the books, with its own $2,500. It trades about a hundred coins instead of 16 and
looks at the market once a day. Setup 07 switched it on (`perps.flow.enabled` in `config.yaml`).

Every trade has an aggressive side: the one that pays the other's price to get in now. Coins whose buyers have been
that side over the last week and month keep doing better than coins whose sellers have, and so do coins whose shorts
pay the longs. So every day at 15:00 UTC (7 AM Pacific) the bot ranks the 100 most traded coins by those numbers and

- buys the ten strongest and shorts the ten weakest, and keeps each until its coin leaves the top or bottom quarter;
- gives a calm coin more money and a wild one less, about twice the account in all, at least $100 down on each trade;
- cuts a trade that has grown past twice its share back to its share, a short at once instead of at the next round;
- takes a short's profit as soon as its coin has fallen 25%, and leaves that coin alone for five days;
- uses no stop, and no target on longs: every stop tested did worse, and so did targets that end the few long runs
  which pay for the rest.

A typical trade lasts eight days, and about half of them win. The results of every test, the bad stretches and the
falls to expect are in [`setups/README.md`](../setups/README.md).

It reads two public sources without a key:

- **Binance's daily files** decide what it trades. The hourly candles say how much aggressive buyers spent. The premium
  index by the minute gives the funding: the rates Binance charged come out by the month only, so the bot works them out
  with Binance's own formula. A day's files are out the next day, all of them by about 13:00 UTC.
- **Hyperliquid** is where it trades: its prices, its order books, and the funding its trades really pay. The ranking
  does not use that funding, because it says much less about the days to come than Binance's.

The first start reads three months of candles and a week of premium files; after that it reads two small files a coin
and a day. Everything it needs is kept in `perps.sqlite`, so a restart carries on where it stood. After the very first
ranking it trades at once. A setup that starts from a clean record (`fresh_start`) empties the account and keeps those
files: the account then ranks the newest day again and trades at once, as after its very first ranking.

In Telegram it says once a day what it traded, and at once when it takes a short's profit, when it cuts a short, when
the account is liquidated, when a coin is delisted, and when Binance's numbers are three hours late:

```text
Follow the buyers · today's trades
🟢 New longs · HYPE $260 · ZEC $180
🔴 New shorts · WIF $240
✅ Closed · SOL long +$34.10
❌ Closed · DOGE short -$12.00
✂️ Cut back · PUMP long +$41.00
10 longs, 9 shorts · account $2,512.40

💰 Follow the buyers · WIF -25%: the short's profit is taken
1 trade closed, +$61.20 · account $2,561.00
```

The hourly text has a block with every trade it holds, the best first, each after its fee and funding:

```text
Follow the buyers · equity $2,612.40
So far +$112.40 · today +$35.00
Normal after 10 days: -$190 to +$350
2 long     +$20  1 short    -$26
HYPE       +$30  WIF        -$26
ZEC        -$10
Next trades Sat Dec 19 07:00 PST
```

From its second day on the block says what is normal at the account's age: nine in ten of the accounts started on any
day of the replay on Hyperliquid's coins stood between those two numbers. Under them it says "Worse than normal".

The settings are in `perps.flow` (defaults in `ctmc/perps/config.py`). `gross` is the one that decides how hard it
trades: the dollars held, longs and shorts together, for each dollar in the account. The largest falls of the
tests, on Hyperliquid's coins since August 2023 and in the older years 2018 to 2020:

| `gross` | since August 2023 | 2018 to 2020 |
|---|---|---|
| 1 | 21% | 36% |
| 2 (as set) | 39% | 63% |
| 3 | 54% | 84% |

If the numbers stop coming for four days it closes everything and waits. If the account, open trades counted, is
worth less than $1,000, it gets another $2,500 of paper money, listed as a refill and never as profit.

To replay the account over the past with the bot's own code (the first run reads about 14 GB of small files from
Binance's public archive and keeps about 400 MB of them in `--data`):

```sh
python research/flow_replay.py --data ~/flow-history --out out --gross 2
python research/flow_replay.py --data ~/flow-history --out out --gross 2 --older     # and 2018 to 2020, on spot coins
```

## Reading the desk report and `perps status`

- **Heartbeat**: fresh when the engine wrote its health within 45 s and says `paper: true`. STALE means
  the service is stopped, crashed or still seeding. `disabled` means `perps.enabled: false`: the service
  idles and beats instead of exiting, so it does not restart in a loop.
- **Fresh start** (`perps status` only, when `perps.fresh_start` was ever used): when the accounts last began
  again at their starting money and the folder that keeps the record before it. `NOT MADE` means the one the
  setting asks for is still owed (see Troubleshooting).
- **Setup**: the name in `perps.setup` and since when it has traded.
- **Books**: equity, open positions and risk, today's net, trades, and the risk gate's pause line (daily
  loss, losing streak, cooldown). `off: opens nothing new` marks a book left out of `open_books`.
- **Market**: price, 1h and 24h change, funding per 8 h, regime, and `waits for:` the readiness items a
  symbol still lacks (for example `1w trend 98/105 bars`). A symbol that waits takes no entries.
- **Feeds**: one row per source, kind and symbol with its age and the reason a row is not ok.
- **Results**: a book is judged only with at least 100 positions and 30 losses; below that every report
  says "too early to tell" and ranks nothing.

## Troubleshooting

- **"blocked in this region (HTTP 451)"** or a 403 naming a region: that venue is off for this run, by
  design. Bars come from the next venue in `sources.bars` (Hyperliquid); liquidations from the streams that
  connect. Nothing to fix unless no bar venue answers: then the desk beats and retries every 30 s.
- **Rate limits** (HTTP 429, 418, Binance's WAF 403) show under "Rate limits seen" and in the feed rows.
  The hub waits them out by itself; repeated ones mean something polls too often. Do not restart in a loop:
  each restart re-seeds from REST.
- **`StoreError`**: the database file belongs to another schema version or holds tables this code did not
  create. The engine stops with that message and changes nothing. Move the file aside and start again (the
  books then start fresh), or restore the right backup.
- **"another perps runner holds ..."**: a second `perps run` on the same data directory. Only one may run;
  stop the other (`docker compose ps`).
- **`Fresh start 08: NOT MADE`** in `perps status`: `fresh_start` asks for a clean record and the copy of the
  record so far could not be made. The line says why; too little disk is the usual reason (the copy needs as
  much free disk as `perps.sqlite` and its `-wal` file take, and 64 MB more). Nothing was emptied, and the desk
  trades on with the accounts as they were. Free the space, then `docker compose restart perps`: the next start
  makes it.
- **Restarts** are safe: positions stay open and saved, waiting orders are dropped (journaled), and the
  next start replays the downtime minute by minute, worst case, before using new prices. A downtime longer
  than the venue's REST reach closes the affected positions `risk_off` (`gap_unreplayable`).
- **No Telegram alerts**: alerts need `alerts.enabled`, all three `TELEGRAM_*` settings in `ctmc.env`, and
  the chat must be the owner's private chat. The perps engine never polls Telegram (the meme runner owns
  that); it only sends.
- **Memory**: the engine aims for about 150 MB; the compose cap is 350 MB. `perps status` shows RSS and CPU.
