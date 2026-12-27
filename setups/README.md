# Trading setups

Every setup the paper bot has traded with: its settings, when it ran, and how it did. All of it is paper money.
The setup trading now is [`config.yaml`](../config.yaml). An older one is copied here when it is replaced.

## Scoreboard

| Setup | On the VM (UTC) | Commit | Live result | Backtest, Oct to Nov 2026 |
|---|---|---|---|---|
| **06 · Two speeds** | not deployed yet | `6737811` | not started | intraday book: same as 04 · long-hold books: [their own results](#06--two-speeds) |
| [05 · Long hold](05-long-hold.yaml) | never deployed | `e04a9c3` | none: it never ran | intraday book: same as 04 · long-hold book: [its own results](#05--long-hold) |
| [04 · Patient](04-patient.yaml) | never deployed | `28520c0` | none: it never ran | 598 trades · -0.11R each · **-$805** (16 coins) |
| [03 · Room to run](03-room-to-run.yaml) | 2026-12-23 16:32 to next deploy | `0a4b744` | not recorded yet · [replayed: -$329](#the-vms-days-replayed) | 1,311 trades · -0.09R each · **-$1,361** (16 coins) |
| [02 · One-minute](02-one-minute.yaml) | 2026-12-22 16:48 to 2026-12-23 16:32 | `7e66ba2` | not recorded yet · [replayed: +$2](#the-vms-days-replayed) | 1,714 trades · -0.21R each · **-$3,857** |
| [01 · Five-minute](01-five-minute.yaml) | 2026-12-21 14:47 to 2026-12-22 16:48 | `1649022`, `fd25d32` | not recorded yet · [replayed: -$39](#the-vms-days-replayed) | 279 trades · -0.20R each · **-$655** |

Live and backtest results are never mixed. "Not recorded yet" means nobody has read the VM's own record into this
page. R is the amount a trade risks; -0.20R means it lost a fifth of its risk on average, after fees. "To next
deploy" becomes a time once the next setup is on the VM. Results are for the `base` book; the long-hold books
(`swing` from setup 05 on, `swing1h` from setup 06 on) each have their own money and their own result, kept apart.
Setups 01 and 02 traded 8 coins. Setups 04 and 05 were each replaced by the next one before they reached the VM.

## The VM's days, replayed

Until the VM's own record is read, this is the nearest thing to it: each setup's own code and settings, run again
over the hours it was live on Binance's real 1-minute prices, after costs. **It is a rebuild, not the VM's
record.** The VM trades Hyperliquid's prices as they stream in, so its own trades differ. Only the `base` book,
whose trades went to Telegram.
[Setup 03 and setup 06, replayed on GitHub](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/52154693941)
(code of commit `7cf1303`).

| Day (Pacific) | Setup | Trades closed | Won | Result |
|---|---|---|---|---|
| Mon Dec 21, from 6:47 AM | 01 | 3 | 0 | **-$32** |
| Tue Dec 22 | 01, and 02 from 8:48 AM | 22 | 6 | **+$61** |
| Wed Dec 23 | 02, and 03 from 8:32 AM | 22 | 2 | **-$132** |
| Thu Dec 24 | 03 | 17 | 9 | **+$43** |
| Fri Dec 25 | 03 | 27 | 7 | **-$169** |
| Sat Dec 26, until 4 PM | 03 | 23 | 4 | **-$137** |

- **Setup 03 alone:** 78 trades, -0.32R each, **-$329**, of which $67 fees. 22 won, with $8.80 on average; 54 lost,
  with $9.67 on average. It lost before costs too, and both ways: longs -$153, shorts -$177. 41 trades ran
  straight into their first stop (-$473).
- **Setup 06 on the same hours:** short-term book 25 trades, -$25 · 4-hour book 6 trades, all still open, -$26 ·
  1-hour book 7 trades, 3 still open, -$64. Together **-$115**. It lost less on those days; it did not win.
- Trades still open when a stretch ends are counted at the last price.

## What each setup did

### 06 · Two speeds
The intraday book and the 4-hour long-hold book are setup 05's, unchanged. New beside them is the `swing1h` book:
the same long-hold rule read on 1-hour candles, with its own $1,000 of paper money. Its trades go to Telegram too.

| | `swing` (since setup 05) | `swing1h` (new) |
|---|---|---|
| Entry | A 4-hour candle closes beyond the high or the low of the 30 candles before it. | A 1-hour candle closes beyond the high or the low of the 120 candles before it: the same five days. |
| Stop | 3 ATR of the 4-hour chart: about 8% away. | 3 ATR of the 1-hour chart: about 4% away. |
| Size | $100 margin, at most $20 lost: usually 2x. | The same margin and the same $20: usually 4x. |
| Exit | A trailing stop 10 ATR (4-hour) behind the best price, and nothing else. | A trailing stop 10 ATR (1-hour) behind the best price, and nothing else. |
| Limits | 8 trades at once, one per coin. | The same, in its own account. |

- **Why:** the long-hold rule is the only thing that made money in any test so far, and it trades about three
  times a week. The same rule on a faster chart trades about three times as often without changing the 4-hour book.
- **How it was picked:** nothing was tuned. The 4-hour rule was moved to 1-hour candles with every number kept:
  five days of candles, a 3 ATR stop, a 10 ATR trail. Before that, 57 versions on 1-hour and 2-hour candles
  (windows of 1 to 7 days, stops of 3 or 4 ATR, trails of 6 to 15 ATR) all made money both before 2024 and from
  2024 on, after fees, slippage and funding: +$3,761 to +$19,234 in all. 20 of them had a losing year.
- **Not a tuned pick:** windows of 3, 7 and 10 days made +$14,141, +$13,396 and +$11,806. The order in which coins
  that signal together are taken moved the result only between +$12,666 and +$13,305. With fees and slippage
  doubled it still made +$9,975.

**Study of the bot's exact rule**: one $1,000 account, all 16 coins, January 2020 to December 2026, after costs.

| | `swing1h` |
|---|---|
| Trades | 3,238, about 39 a month |
| Result | **+$13,305** · +0.24R a trade |
| Winners | 28% of trades · average winner +3.2R (+$57) · average loser -0.9R (-$16) |
| Longs and shorts | longs +$12,312 · shorts +$993 |
| Hold | median 2 days · winners 7 days · losers 1 day · longest 31 days |
| By the year a trade closed | 2020 +$1,668 · 2021 +$3,042 · 2022 +$428 · 2023 +$721 · 2024 +$4,681 · 2025 +$1,535 · 2026 +$1,188 · still open at the end +$42 |
| Losing months | 37 of 84 · worst -$535 · best +$1,937 |
| Longest wait for a new high | 249 days |
| Longest run of losses | 37 trades |
| Largest drawdown | $2,086 |
| June to November 2026 | 304 trades · +$1,301 (the months the intraday setups were tested on) |

Read it with care:
- **It is a study of the rules, not a backtest of the bot and not a live result.** The limits are the ones listed
  under setup 05: Binance hourly candles, a coin list chosen in 2026, half of the coins young.
- **The profit is a few big runs again.** The ten best trades made 59% of it and one trade (XRP, November 2024)
  made 15%. Without the best thirty, the other 3,208 lose $512. Trades that ended within two days lost $27,269
  together; trades held a week or longer made $37,582.
- **It is not a second, independent bet.** A third of its trades opened while the 4-hour book held the same coin
  the same way, so there the two books double up. Month by month the two results move together only loosely
  (correlation 0.26): in the study the two books together made +$26,922 and lost money in 31 of 84 months, against
  38 for the 4-hour book alone.
- **What to expect on the VM:** about nine trades a week, seven of ten closed at a small loss of about $16, and
  months without a new high. A few weeks of results say nothing either way.
- **How often it is up:** in the 16-month test below, the two long-hold accounts together, open trades counted,
  were up on 46% of the days, 43% of the weeks, 57% of the four-week stretches and 70% of the three-month ones
  (worked out from the runs' trade lists at hourly prices). More red days than green ones is normal for it.

**Inside the bot** (backtests of the bot's own code, kept apart from the study): all 16 coins, August 2025 to
November 2026 in two halves, each book on its own $1,000, after fees, slippage and funding.

| Book | | Aug 2025 to Mar 2026 | Apr to Nov 2026 | Both |
|---|---|---|---|---|
| `swing` | the bot | 157 trades · +0.98R · **+$2,822** | 112 trades · +0.69R · **+$1,402** | 269 trades · **+$4,225** |
| | the study | 164 trades · +$2,912 · range +$2,213 to +$3,102 | 109 trades · +$1,530 · range +$480 to +$1,534 | |
| `swing1h` | the bot | 455 trades · +0.07R · **+$580** | 416 trades · +0.18R · **+$1,066** | 871 trades · **+$1,646** |
| | the study | 442 trades · +$866 · range +$526 to +$950 | 409 trades · +$1,367 · range +$900 to +$1,519 | |

The study rows start with no open trades on the same day, the only fair comparison. A book holds eight trades.
When more coins signal than it has room for, the bot takes the highest scores and the study the coin list's
order; the range is what the study made over 100 random orders (the middle 90 of them).
Results: [4-hour book](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51501670636) ·
[1-hour book](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51509370368)

- **Both books made money in both halves, and one trade is most of it.** ZEC long, bought 6 September 2025 at
  $43.83 with 3x, held 82 days, stopped out at $496: **+$3,308**, funding included. Without it the 4-hour book
  lost $485 in the first half and made $917 over the 16 months. The study holds the same trade (+$3,311). In 5
  of its 100 random orders the book was full that day: those bought ZEC weeks later, made $550 to $1,714 on it,
  and 2 of them ended the half at a loss.
- **The 1-hour book's edge is thin.** It made +0.07R and +0.18R a trade. Its ten best trades made more than its
  whole profit in each half, and the 95% range of its R per trade reaches below zero in both halves. So does
  the 4-hour book's in the first half.
- **This is not new proof.** These 16 months are inside the seven years the study covers, so the two were bound
  to agree. What it shows is that the bot trades the studied rule with its own stops, costs and safety rules.
  New evidence can only come from the VM.
- **The bot trades the studied rule.** All 1,140 of its entries are setups of the study, taken on the minute the
  candle closed. Given a slot for every coin, the study makes the same trade 827 times: on those the bot made
  +$4,346 and the study +$4,314.
- **Eight slots decide which setups are traded.** Of the study's 8,839 setups in these months the bot traded
  1,140. It already held the coin for 4,372, all eight slots were taken for 3,206, the stop was too wide for any
  leverage for 31, and it had just been stopped out of the coin for 6. It passed on 84 for a safety rule: 41
  because HYPE and PUMP were too new (the bot wants 141 daily candles of a coin first), 33 in the daily US data
  window, 2 on the test's last candle, and 8 that were not looked up (a liquidation cascade in the one that was).
- **The bot reads its stop every minute, the study once an hour.** That closed 25 trades of the 1-hour book
  earlier: for the better in the crash of 10 October 2025 (+$229 in the first half) and for the worse in the
  rally of August 2026 (-$321 in the second). The 4-hour book's exits match the study's within the hour, but one.
- **PUMP was traded too early in these runs.** Binance used the PUMPUSDT ticker for another token until June
  2025, and the backtest read that token's candles as PUMP's history. PUMP so counted as old enough from the end
  of August 2025 instead of the end of November. The 16 trades taken before then are on PUMP's real prices: +$7
  in the 4-hour book and +$214 in the 1-hour book. Fixed since (`history.REUSED_TICKER_SINCE`); the figures here
  are the runs as they were.
- **Smaller checks before these.** On six coins in October and November 2026 the 4-hour book made 13 trades and
  +$435 (study: 13 trades, +$437, 12 entries on the same candle) and the 1-hour book 57 trades and -$34 (study:
  61 trades, -$75, 56 on the same candle). There the bot refused two entries during a liquidation cascade, which
  the study took and lost $35 on, and took one an hour late because of the US data window. These backtests look
  for an entry every 15 minutes to save time and the VM looks every minute: run every minute, the 4-hour book
  made the same 13 trades and the same +$435.

### 05 · Long hold
The intraday book is setup 04's, unchanged. New beside it is the `swing` book: built to hold a trade for days to
months, with its own $1,000 of paper money. Its trades go to Telegram too.

| Long-hold book | Rule |
|---|---|
| Entry | A 4-hour candle closes beyond the high or the low of the 30 candles before it. Long or short, no other filter. |
| Stop | 3 ATR of the 4-hour chart away from the price: about 8% on a typical trade. |
| Size | $100 margin. Leverage is the highest of 1x to 10x that keeps the planned loss within $20: usually 2x. |
| Exit | A trailing stop 10 ATR behind the best price, and nothing else. No target, no breakeven, no time limit. |
| Limits | 8 trades at once, one per coin. |

- **Why:** setups 02 to 04 lost before costs, so the intraday entries were the problem, and the ask was for trades
  that can be held for days to months.
- **How it was picked:** [`research/long_hold.py`](../research/long_hold.py) tried 144 versions of the idea (4-hour
  and daily candles; different lookbacks, stops, trails and trend filters) on each coin's hourly history since
  2019, after fees, slippage and funding. All 144 made money both before 2024 and from 2024 on. vectorbt ran them,
  and a second, plain simulator had to reproduce its trades one for one (4,006 of 4,006).
- **Not a tuned pick:** in one account with the book's limits, the settings next to this one all made money as well
  (+$8,215 to +$23,429), and the order in which coins that signal together are taken moved the result only between
  +$11,692 and +$14,602. A closer stop did better on paper; this one keeps the far stop.

**Study of the bot's exact rule**: one $1,000 account, all 16 coins, January 2020 to December 2026, after costs.

| | |
|---|---|
| Trades | 1,119, about 13 a month |
| Result | **+$13,811** · +0.68R a trade |
| Winners | 29% of trades · average winner +4.6R (+$82) · average loser -0.9R (-$16) |
| Longs and shorts | longs +$13,308 · shorts +$502 |
| Hold | median 8 days · winners 30 days · losers 5 days · longest 136 days |
| By the year a trade closed | 2020 +$639 · 2021 +$3,277 · 2022 +$129 · 2023 +$285 · 2024 +$5,099 · 2025 +$2,930 · 2026 +$1,300 · still open at the end +$152 |
| Losing months | 38 of 83 · worst -$318 · best +$3,349 |
| Longest wait for a new high | 324 days |
| Longest run of losses | 29 trades |
| Largest drawdown | $2,155 |
| June to November 2026 | 82 trades · +$943 (the months the intraday setups were tested on) |

Read it with care:
- **It is a study of the rules, not a backtest of the bot and not a live result.** It reads Binance hourly candles.
  The bot trades Hyperliquid prices, checks the stop every minute, and takes no entry around scheduled US
  releases. Backtests of this book inside the bot are listed under [setup 06](#06--two-speeds).
- **The profit is a few huge runs.** The ten best trades made 77% of it and one trade (ZEC, autumn 2025) made 24%.
  Without the best thirty, the other 1,089 lose $1,149. Trades that ended within a week lost $8,421 together;
  trades held a month or longer made $21,760.
- **The coin list was chosen in 2026.** A coin is on it because it did well or drew attention, and that flatters
  any test on its past. Half of the coins are young: seven have prices back to 2020, seven only from 2024 or later.
- **What to expect on the VM:** about three trades a week, seven of ten closed at a small loss, nearly half of the
  months down, and sometimes most of a year without a new high. A few weeks of results say nothing either way.

### 04 · Patient
Stops at least 3 ATR away, a trailing stop 6 ATR behind the best price, winners held up to four days, and pickier
entries (score 60, a clearer trend). Re-entry and the 16 coins stay. The `loose` book still takes lower-scored ones.
- **Why:** the best of ten versions on August and September 2026, then checked on October and November.
  [All ten versions](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51367420161)

| Same 8 coins, after costs | Aug to Sep 2026 | Oct to Nov 2026 |
|---|---|---|
| 04 · Patient | 267 trades · +0.26R · **+$742** | 324 trades · -0.05R · **-$172** |
| 03 · Room to run | 708 trades · -0.02R · **-$118** | 786 trades · -0.16R · **-$1,248** |
| 02 · One-minute | 1,546 trades · -0.16R · **-$2,060** | 1,714 trades · -0.21R · **-$3,857** |

| All 16 coins, after costs | Jun to Jul 2026 | Aug to Sep 2026 | Oct to Nov 2026 |
|---|---|---|---|
| 04 · Patient | 549 trades · -0.21R · **-$1,253** | 559 trades · -0.01R · **-$178** | 598 trades · -0.11R · **-$805** |
| 03 · Room to run | 1,305 trades · -0.20R · **-$2,813** | 1,358 trades · -0.10R · **-$1,002** | 1,311 trades · -0.09R · **-$1,361** |

- **Not profitable:** June and July played no part in choosing it, and it lost there, before costs too. It loses less
  than setup 03 mainly because it trades less. [16-coin results](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51418121892)
- **Lesson:** breakouts of the last hour's range are most of the trades and most of the loss. Stops and exits can't fix
  a weak entry, so entries are next.
- **Entries, tested next:** four versions of this setup, each with stops at least 4 ATR away.

| All 16 coins, after costs | Apr to May 2026 | Jun to Jul 2026 | Aug to Sep 2026 | Oct to Nov 2026 |
|---|---|---|---|---|
| With the 4 ATR stop only | 429 trades · -0.19R · **-$878** | 375 trades · -0.13R · **-$547** | 383 trades · +0.05R · **+$182** | 440 trades · -0.06R · **-$296** |
| No breakout entries | 321 trades · -0.20R · **-$638** | 272 trades · -0.13R · **-$390** | 294 trades · +0.07R · **+$207** | 369 trades · -0.08R · **-$354** |
| No breakout entries, score 45 | 366 trades · -0.22R · **-$802** | 326 trades · -0.12R · **-$448** | 341 trades · +0.01R · **-$39** | 416 trades · -0.09R · **-$466** |
| Breakouts of the day's range | 413 trades · -0.19R · **-$849** | 374 trades · -0.15R · **-$670** | 379 trades · +0.04R · **+$139** | not finished: the run hit its time limit |

- **None is profitable.** Every version lost in three of the four periods, before costs too. Without the breakout
  entries the bot loses about the same on each trade and only trades less, so breakouts were not the problem: in
  eight months of tests these intraday entries showed no edge. Nothing here was shipped.
  [Results](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51453365555)

### 03 · Room to run
Stops at least 2 ATR away (twice as far), a trailing stop that starts at 1.5R and stays 5 ATR behind the best price,
winners held up to 48 hours, a way back in after a stop-out (at most two in a row), and 16 coins instead of 8.
- **Why:** in setup 02, half of the stopped-out trades went on to move about 1.5R or more the right way within four hours.
- **Backtest:** win rate 33%, fees $1,030, largest drawdown $1,511, all 16 coins.
  [Request and results](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51380210175/backtest-config)
- **Lesson:** room helped (-0.21R became -0.16R on the same 8 coins), but it still took too many weak trades. Re-entry changed almost nothing.

### 02 · One-minute
Decisions every minute from 1m, 5m and 15m candles, wicks, memes read with their leader coin, $100 margin a trade.
- **Backtest:** win rate 25.6%, average hold 1.7 h, fees $1,884, largest drawdown $1,611.
  [Request and results](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51111971580/backtest)
- **Lesson:** many more trades at the same loss per trade. Stops sat too close, and costs were 0.2R a trade.

### 01 · Five-minute
Decisions every five minutes, trend read from the higher timeframes, $75 margin a trade.
- **Backtest:** win rate 23.5%, average hold 2.3 h, fees $305, largest drawdown $863.
  [Request and results](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51111971580/backtest-before)
- **Lesson:** too few trades to learn from quickly, and still a loss after costs.

Setups before 2026-12-21 14:47 were first-day drafts and are only in the git history.

## Run an old setup again

In `research/perps-request.json`, list the files under `setups`, put `backtest` in `jobs`, set the dates, and push.
GitHub runs them side by side on the same days, each with its own coins, and saves the results on the `claude/perps-research-results` branch.
An old setup runs with its own settings on today's code, so small differences from its first result are normal.

    "jobs": ["backtest"], "setups": ["config.yaml", "setups/02-one-minute.yaml"]

## Run the long-hold study again

The study needs vectorbt, which the bot does not use, and about 50 MB of public Binance history (downloaded on
the first run). `--book` gives the 4-hour book's table above and `--book swing1h` the 1-hour book's; without
`--book`, the script runs the 144 versions.

    pip install -r requirements.txt -r research/requirements-research.txt
    python research/long_hold.py --data ~/ctmc-history --cache ~/ctmc-history/hourly.npz --out out/long_hold --book
    python research/long_hold.py --data ~/ctmc-history --cache ~/ctmc-history/hourly.npz --out out/long_hold --book swing1h

## When a new setup replaces this one

1. Copy `config.yaml` to `setups/NN-name.yaml`, with the archive line at the top and its `symbols` written out.
2. Put the new settings in `config.yaml`, with the setup's name in `perps.setup` (Telegram and the reports show
   it), and add both to the scoreboard.
3. After the deploy, fill in the dates and the old setup's live result. The deploy's own log has it: its last step,
   *Print the VM's paper results*, prints what runs now, the replaced setup's report from its deploy to this one,
   and the last 30 days. The report lists every book, then goes day by day through the books that are sent to
   Telegram. The same report, asked for on the VM:

       cd /opt/ctmc
       docker compose exec perps python -m ctmc perps report --start 2026-12-22T16:48 --end 2026-12-23T16:32

   `--start` and `--end` are UTC times: when that setup went live and when it was replaced. The bot's paper
   history stays on the VM through every deploy.
