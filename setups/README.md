# Trading setups

Every setup the paper bot has traded with: its settings, when it ran, and how it did. All of it is paper money.
The setup trading now is [`config.yaml`](../config.yaml). An older one is copied here when it is replaced.

## Scoreboard

| Setup | On the VM (UTC) | Commit | Live result | Backtest, Oct to Nov 2026 |
|---|---|---|---|---|
| **08 · With the trend** | not deployed yet | `4659d6c` | not started | the short-term book: [with and without the new rule](#08--with-the-trend) · all else: same as 07 |
| [07 · Follow the buyers](07-follow-the-buyers.yaml) | 2026-12-30 21:59 to next deploy | `8af4d19` | started, nothing closed yet | the books: same as 06 · the new account: [its own results](#07--follow-the-buyers) |
| [06 · Two speeds](06-two-speeds.yaml) | never deployed | `6737811` | none: it never ran | intraday book: same as 04 · long-hold books: [their own results](#06--two-speeds) |
| [05 · Long hold](05-long-hold.yaml) | never deployed | `e04a9c3` | none: it never ran | intraday book: same as 04 · long-hold book: [its own results](#05--long-hold) |
| [04 · Patient](04-patient.yaml) | never deployed | `28520c0` | none: it never ran | 598 trades · -0.11R each · **-$805** (16 coins) |
| [03 · Room to run](03-room-to-run.yaml) | 2026-12-23 16:32 to 2026-12-30 21:59 | `0a4b744` | 165 trades · -0.34R each · **-$580** · [day by day](#the-vms-own-record) | 1,311 trades · -0.09R each · **-$1,361** (16 coins) |
| [02 · One-minute](02-one-minute.yaml) | 2026-12-22 16:48 to 2026-12-23 16:32 | `7e66ba2` | with 01: 35 trades · **-$217** · [day by day](#the-vms-own-record) | 1,714 trades · -0.21R each · **-$3,857** |
| [01 · Five-minute](01-five-minute.yaml) | 2026-12-21 14:47 to 2026-12-22 16:48 | `1649022`, `fd25d32` | see 02: the VM's record does not split the two | 279 trades · -0.20R each · **-$655** |

Live and backtest results are never mixed. A live result is the VM's own record, read from a deploy's log. R is the
amount a trade risks; -0.20R means it lost a fifth of its risk on average, after fees. "To next
deploy" becomes a time once the next setup is on the VM. Results are for the `base` book; the long-hold books
(`swing` from setup 05 on, `swing1h` from setup 06 on) and the buyers' account (`flow`, from setup 07 on) each have
their own money and their own result, kept apart.
Setups 01 and 02 traded 8 coins. Setups 04, 05 and 06 were each replaced by the next one before they reached the VM.
Setups 01 to 07 traded on in the same paper accounts. Setup 08 starts from a clean record: every account begins
again at its starting money, and what the setups before it recorded is kept on the VM
([where and how to read it](#when-a-new-setup-replaces-this-one)).

## The VM's own record

What the bot on the VM itself wrote down, printed by the deploy of 2026-12-30
([its log](https://github.com/bIipn/CTMC/actions/runs/52804351712), step *Print the VM's paper results*). The
`base` book, whose trades went to Telegram, after costs.

| Day (Pacific) | Setup | Trades closed | Won | Result | Account at the end of the day |
|---|---|---|---|---|---|
| Mon Dec 21 | 01 | 3 | 0 | **-$27** | $973 |
| Tue Dec 22 | 01, and 02 from 8:48 AM | 20 | 3 | **-$100** | $879 |
| Wed Dec 23 | 02, and 03 from 8:32 AM | 28 | 3 | **-$180** | $1,737, with $1,000 of paper money added |
| Thu Dec 24 | 03 | 22 | 10 | **+$26** | $1,728 |
| Fri Dec 25 | 03 | 28 | 4 | **-$239** | $1,505 |
| Sat Dec 26 | 03 | 23 | 2 | **-$144** | $1,345 |
| Sun Dec 27 | 03 | 17 | 3 | **-$80** | $1,368 |
| Mon Dec 28 | 03 | 21 | 9 | **-$36** | $1,309 |
| Tue Dec 29 | 03 | 19 | 11 | **+$55** | $1,296 |
| Wed Dec 30, until 1:59 PM | 03 | 19 | 6 | **-$72** | $1,202 |
| All | | 200 | 51 | **-$797** | |

- **All setups together:** 200 trades, -0.39R each, **-$797**. Two days of ten closed their trades with a gain, and
  one day of eleven ended with the account higher than it began, open trades counted.
- **Setup 03 alone** (Dec 23, 8:32 AM, to Dec 30, 1:59 PM): 165 trades, 48 won, -0.34R each (95% range -0.51R to
  -0.14R), **-$580**, largest fall $677. Of its 110 losers, 101 ended on the stop.
- **Setups 01 and 02 together:** 35 trades, **-$217**. The record does not split Tuesday between the two.
- **Every short-term book lost in setup 03's week.** The other 14 take the same signals with one rule changed, each
  in its own paper account: from -$12 (`score80`, only 4 trades) to -$1,695 (`stop5m`, 440 trades, 12% won). The
  least bad with 100 trades or more were `conviction` (-$164) and `loose` (-$255).
- **Against the replay below:** for setup 03 the replay said -0.28R a trade over 119 trades; the VM made -0.34R a
  trade over 165. A little worse, and inside what chance explains.

## The VM's days, replayed

Made before the VM's own record could be read: each setup's own code and settings, run again over the hours it was
live on Binance's real 1-minute prices, after costs. **It is a rebuild, not the VM's record.** The VM trades
Hyperliquid's prices as they stream in, so its own trades differ. Only the `base` book.
[Setup 03 and the books of setup 07, replayed on GitHub](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/52570108780)
(code of commit `6f37498`).

| Day (Pacific) | Setup | Trades closed | Won | Result |
|---|---|---|---|---|
| Mon Dec 21, from 6:47 AM | 01 | 3 | 0 | **-$32** |
| Tue Dec 22 | 01, and 02 from 8:48 AM | 22 | 6 | **+$61** |
| Wed Dec 23 | 02, and 03 from 8:32 AM | 22 | 2 | **-$132** |
| Thu Dec 24 | 03 | 17 | 9 | **+$43** |
| Fri Dec 25 | 03 | 27 | 7 | **-$169** |
| Sat Dec 26 | 03 | 29 | 4 | **-$210** |
| Sun Dec 27 | 03 | 19 | 2 | **-$93** |
| Mon Dec 28, until 4 PM | 03 | 16 | 9 | **+$94** |

- **Setup 03 alone:** 119 trades, -0.28R each, **-$402**, of which $102 fees. 33 won, with $12.46 on average; 82 lost,
  with $9.92 on average. It lost before costs too, and both ways: longs -$120, shorts -$282. 66 trades ran
  straight into their first stop (-$728).
- **The books of setup 07 on the same hours** (setup 06's, unchanged): short-term book 45 trades, -$97 · 4-hour book
  10 trades, 8 still open, -$50 · 1-hour book 13 trades, 5 still open, -$121. Together **-$268**. The short-term
  trades lost less than setup 03's; none of the three won. Setup 07's new account is not in these numbers.
- Binance left out the prices of TRUMP for December 28, so no setup trades it on that day.
- Trades still open when a stretch ends are counted at the last price.

## What each setup did

### 08 · With the trend
Setup 07, unchanged, with one new rule for the short-term book `base`: it takes a setup only on the side the 4-hour
long-hold book (`swing`) holds in that coin at that minute. `swing` holds about 8 of the 16 coins at a time, each
one way, for a week or two. Where it holds nothing, or holds the other way, `base` passes (skip reason `guide`). A
trade that is open keeps its own stops when `swing` closes. Every other book and account trades as in setup 07.

- **It starts from a clean record.** At its first start on the VM every account begins again at its starting
  money: $1,000 in each book and $2,500 in the buyers' account, with no open trade, no gain and no loss
  (`fresh_start: "08"` in `config.yaml`). Everything setups 01 to 07 recorded is first copied to
  `data/perps-archive/before-08/` on the VM and stays readable there. The trades setup 07 still holds at that
  minute, its long holds and the buyers' account's positions, are paper positions: they are put away as they
  stand, not closed. The 4-hour book begins without trades like every other account, so `base` has nothing to
  follow at first and takes its first trade only once the 4-hour book has opened one. The buyers' account ranks
  and trades again within minutes. The saved candles stay, so nothing is loaded again.
- **Why:** the ask was to learn from setup 03's winning trades and green days. Its winners are trend rides, and one
  of the 39 rules tried on them (see 03) looked like a real filter in the seven months it was first looked at:
  only on the 4-hour book's side, -0.02R a trade against -0.19R for the rest.
- **Tested on setup 07's own short-term rules,** February to November 2026, all 16 coins, after costs, with the
  bot's own engine: the rules on every setup and the rules only with the trend, side by side in one replay.

| 2026 | Feb | Mar | Apr | May | Jun | Jul | Aug | Sep | Oct | Nov | All ten |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Every setup: trades | 246 | 284 | 280 | 332 | 275 | 274 | 280 | 279 | 307 | 293 | 2,850 |
| R each | +0.26 | -0.05 | -0.31 | -0.16 | -0.19 | -0.22 | +0.02 | -0.03 | -0.18 | -0.05 | -0.10 |
| Result | **+$557** | -$109 | -$1,017 | -$539 | -$591 | -$657 | -$82 | -$89 | -$611 | -$224 | **-$3,361** |
| Only with the trend: trades | 70 | 81 | 80 | 119 | 102 | 95 | 93 | 78 | 106 | 105 | 929 |
| R each | +0.34 | -0.19 | -0.28 | -0.03 | -0.19 | -0.16 | +0.02 | -0.21 | -0.10 | +0.24 | -0.06 |
| Result | **+$260** | -$172 | -$269 | -$25 | -$211 | -$173 | **+$30** | -$153 | -$126 | **+$271** | **-$567** |
| The 4-hour book itself | -$240 | -$213 | $0 | +$272 | -$36 | +$129 | +$773 | +$127 | +$122 | +$199 | **+$1,132** |

- **What it does:** it takes about a third of the trades (3 a day instead of 9) and loses about a sixth as much:
  -$567 against -$3,361. It ended better in seven of the ten months (not in February, March and September).
  Counted together with the 4-hour book, the largest fall was $1,211 instead of $3,694.
- **What it does not do:** show that it picks better trades. A trade came to -0.06R with the trend and -0.10R on
  every setup, a gap chance gives easily (t +0.5). Picking the same number of trades at random each month would
  have ended at -$1,150 on average, nine times in ten between -$1,829 and -$462.
  With the trend ended at -$567: toward the good end of that range and still inside it, about one random pick in
  12 does as well. So about four fifths of what it saves comes from trading less, whichever trades are dropped.
  In February, March and May, the months this rule had never been looked at, it made +$64 against -$90.
  The short-term trades still lose. They lose less mainly because there are fewer of them.
- **The same over sixteen months, counted on GitHub's own runs:** the every-setup side is on GitHub from August
  2025 on, two months at a time without a break
  ([run 52803909225](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/52803909225), candidate
  `now` at commit `8af4d19`). Keeping only its trades on the side the 4-hour book held
  ([run 51501670636](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51501670636)) is a count
  on finished trades, not the engine, and it says the same: 29% of the trades and 23% of the loss (-$776 against
  -$3,332), better in 11 of the 16 months, and inside what as many trades picked at random give (-$1,086 on
  average, nine times in ten between -$2,023 and -$102).
  In the six months before February 2026, which the search for this rule never saw, every setup ended at -$25 and
  the trend side at -$130: where the rules break even, trading less saves nothing.
- **Nothing is lost for the record:** the 14 comparison books trade as before, none of them follows the 4-hour
  book. `ride` is now what `base` was:
  it differs only in letting a trailing winner run seven days instead of four, and in these ten months no
  trade got that far (the longest ran 80 hours). What `base` would have done without the rule stays on record
  there.
- **Also new, an honest record of the setups nobody took.** The shadow run follows them so that each filter can be
  judged by what it kept out. It follows 500 at once, and until now a 501st pushed out the oldest one unrecorded.
  The oldest are the long runners, so only quick stop-outs were kept: a replayed week gave 6,634 outcomes, none
  longer than 6 hours, 5% of them winners. Now a setup that arrives while 500 are open is left out and counted, and
  every shadow trade is followed to its end. The same week gives 6,478 outcomes, up to 75 hours long, 36% winners;
  of the setups the short-term book's filter passed, 44% won, like the book's own trades (47%). The filter tables
  of older backtest reports made skipped setups look far worse than they were. No result on this page rests on
  them, and no paper trade was affected.
- **How it was run:** a month at a time, each month starting without open trades. That costs almost nothing: the
  ten months of the every-setup side add up to -$3,361 over 2,850 trades, and GitHub's own two-month runs
  of the same rules over the same months to -$3,307 over 2,843 (run 52803909225, linked above). To run
  a month again: the two candidates of [`research/candidates.yaml`](../research/candidates.yaml), as in
  [one span by hand](../research/README.md). `now` is the with-the-trend side and saves the 4-hour book's trades
  beside its own; `every_setup` is the every-setup side. A week run that way came out the same as the replay,
  trade for trade, on both sides.

### 07 · Follow the buyers
Setup 06's books, unchanged, and beside them a new paper account with $2,500 of its own. Once a day it ranks the
coins by who is pushing them. It buys where buyers press hardest and shorts where sellers do, and it lets funding
have its say: a coin whose longs pay a lot is a worse long and a better short. Its trades go to Telegram too.

| The new account | Rule |
|---|---|
| Coins | The 100 perps with the most volume (middle day of the last 30 on Binance), at least 60 days old, that trade for $100,000 a day or more on Hyperliquid. |
| Ranking | The average of four places in line: the share of the volume that aggressive buyers took, over 7 and over 30 days (high is good), and the funding longs paid on Binance, over 3 and over 7 days (low is good). |
| Longs | The best tenth, at most 10 coins. Kept until the coin leaves the best quarter. |
| Shorts | The worst tenth, at most 10 coins. Kept until the coin leaves the worst quarter or has fallen 25%. Then the profit is taken and the coin left alone for five days. |
| Size | $2 held for each dollar in the account, longs and shorts together, over 20 trades: about $250 each at the start, at least $100 of it paid down. A calm coin gets up to twice as much, a wild one down to half. |
| Protection | A trade that has grown to twice its share is cut back to it, a short within the minute. No stops: every one tested did worse. |
| When | Once a day at 15:00 UTC (7 AM Pacific), from the numbers of the day before. |

- **Why:** the ask was for the most profitable method for perps, long and short, over 18 months, 24 months and
  several more years.
- **Why not simply the past's best version:** 214,182 versions of six kinds of chart rules (breakouts, crossing
  averages, momentum, pullbacks, fades, rotation) were run on 16 coins, 2020 to 2026. The best one of the last 18
  months turned $1,000 into $898,133. The same version turned $1,000 into $13 in the 18 months before. Changing
  every month to the best version of the past 18 months left 8 cents of each dollar since 2021, and to the best of
  the past 24 months 61 cents. The past's winner is mostly luck.
- **How this one was found:** 55 ideas were tested on every crypto perp Binance ever listed, the dead ones
  included (711). Two held up in every period: who the aggressive side is, and what funding costs. This account is
  those two and nothing else.
- **Not a tuned pick:** of 560 other settings (which of the numbers, how many coins to rank, how many to hold, when
  to let go) 91% made money in 2024 to 2026, and so did all 56 that use the same four numbers. A second program,
  written from zero, gave the same results. It still made money with costs tripled, with numbers two days old, and
  at every hour from 12:00 to 19:00 UTC.

![What $2,500 of paper money became on Hyperliquid's coins, 2x, August 2023 to December 2026](https://raw.githubusercontent.com/bIipn/CTMC/claude/perps-research-results/runs/52232127328/flow-replay/hyperliquid-2x/account.png)

**The bot's own code, replayed** hour by hour to 26 December 2026, after fees, slippage and funding. Hyperliquid's
coins are its own list as it stood each day, since August 2023. They are ranked by Binance's funding, as the bot does
it. What the trades pay is the funding Hyperliquid itself charged:

| Dollars held per dollar | 1x | **2x (as set)** | 3x |
|---|---|---|---|
| $2,500 became | $16,577 | **$93,380** | $470,263 |
| Last 12 months | x1.56 | **x2.42** | x3.70 |
| Last 18 months | x2.41 | **x5.62** | x12.73 |
| Last 24 months | x3.93 | **x14.27** | x50.10 |
| All 41 months | x6.63 | **x37.35** | x188.11 |
| Largest fall on the way | 21% | **39%** | 54% |
| Worst day · worst month | -5% · -10% | **-9% · -20%** | -13% · -30% |

And as many years as there are, each in a market of its own, at 2x:

| | Growth | By year | Largest fall | Longest wait for a new high |
|---|---|---|---|---|
| Hyperliquid's coins, since August 2023 | **x37.35** | 2023 x1.36 · 2024 x1.83 · 2025 x6.05 · 2026 x2.47 | 39% | 138 days |
| Every perp Binance ever listed, since 2021 | **x499** | 2021 x8.08 · 2022 x1.76 · 2023 x2.29 · 2024 x1.87 · 2025 x4.64 · 2026 x1.77 | 39% | 346 days |
| Binance's spot coins, 2018 to 2020 | **x2.60** | 2018 x1.15 · 2019 x1.04 · 2020 x2.18 | 63% | 508 days |
| Of that, before July 2020 | **x1.45** | 2018 x1.15 · 2019 x1.04 · to June 2020 x1.22 | **63%** | 330 days, not over by then |

[All reports, trades and pictures](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/52232127328/flow-replay) · run it again: `python research/flow_replay.py`

Read it with care:
- **The last row is the honest one.** The ideas behind the rules were tested from July 2020 on. At the two and a half
  years before, nobody had looked, and there the account made 45% in all at 2x, no more than at 1x, and fell 63% on
  the way. At 3x it lost 39% and fell 83%. (Those coins had no perps: no funding, so the ranking went by the
  buyers alone, and shorts nobody could have opened then.) **Expect less than the newest years show.** A year with
  half of the edge gone would make about x1.5, and one such year in seven would lose; with none of it left the account
  would shrink.
- **Count on the lower numbers.** The totals hang on small things. Ranked by the funding Binance published as charged,
  instead of the bot's own reading of it from the public files, the account made x31 in all and x10 in the last 24
  months on Hyperliquid's coins. On all of Binance's coins it was the other way round: [x659](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/52178687399/flow-replay)
  instead of x499. And with the files a day late it made x28 and x10 on Hyperliquid's coins. The idea is the
  same every time, so these differences are luck.
- **The signal itself is no accident of the newest years.** How well the buyers' ranking told the coming week's
  winners from its losers (rank correlation): January 2018 to June 2020, where nobody had looked, +0.034 (t 2.3) ·
  September 2020 to June 2023 +0.041 · July 2023 to December 2026 +0.039. It is small and it is there: this is a
  small edge taken 40 times a month.
- **The best trades carry it.** On Hyperliquid's coins 1,691 trades closed and 53% of them won. Without the best 50
  the rest make 6%, added up. A winner must not be sold early, which is why longs have no target.
- **It does not bet on the market.** Longs and shorts balance. On Hyperliquid's coins 3% of its daily moves followed
  those of the hundred biggest coins, and on all of Binance's under 1% (15% in 2025, the most in any year). Since 2021 it
  made about 1% on days when those coins fell by more than 3% on average, and little on days when they rose as much.
- **It has bad stretches.** On Hyperliquid's coins it fell by 21% to 36% in every year. December 2026 has
  brought 1% so far, and 2026 made less than 2025.
- **The profit target on shorts was found late,** on the same years, after about 100 versions of stops and targets.
  It more than doubled the result there and changed nothing in 2018 to 2020. Without it, at 2x: x18 with a fall of 39%.
- **Part of the profit is funding received.** On Hyperliquid's coins it was 17% of what the trades closed in 2025 made
  and 28% in 2026; on all of Binance's coins 36% and all of it.
- **It does not grow without end.** From about $1 million on, its own trades would move the smaller coins' prices.

**What to expect on the VM:** about 10 trades closed a week, held 9 days in the middle, about half of them winners, a
little more green days than red ones (56%), and 4 months of 5 up if the edge stays as it was. A few weeks say
little. How often the account was up some time after its start, whatever day of these replays it started on, and the
worst of those starts, at 2x:

| Time since the start | Hyperliquid's coins, since August 2023 | All of Binance's perps, since 2021 | Spot coins, 2018 to 2020 |
|---|---|---|---|
| 1 week | 67% · -18% | 61% · -22% | 57% · -31% |
| 1 month | 77% · -20% | 71% · -25% | 59% · -33% |
| 3 months | 90% · -20% | 79% · -27% | 65% · -41% |
| 6 months | 93% · -18% | 87% · -28% | 63% · -55% |
| 12 months | always · +13% | over 99% · -1% | 72% · -45% |

So a red month is normal. (The starts overlap: the first column holds little more than three separate years.) Three
months after the start the account has never been down by more than 20% on Hyperliquid's coins. If that happens on the
VM, the edge has probably gone and it is time to stop the account. With every hourly report Telegram says what is normal
at the account's age, the range that nine in ten of the first column's starts stood in, and it says so when the account
does worse.

**The whole desk in the same six months,** June to November 2026. Each part in its own paper account and its own test,
after costs, for the money it has on the VM:

| Part | Paper money | Trades closed | Result |
|---|---|---|---|
| Follow the buyers, at 2x | $2,500 | 263 | **+$1,350** |
| [Long holds, 4-hour candles](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51501670636/sweep-2026-04-01) (`swing`) | $1,000 | 82 | **+$987** |
| [Long holds, 1-hour candles](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51509370368/sweep-2026-04-01) (`swing1h`) | $1,000 | 306 | **+$872** |
| [Short-term trades](https://github.com/bIipn/CTMC/tree/claude/perps-research-results/runs/51418121892) (`base`) | $1,000 | 1,706 | **-$2,236** |

The short-term trades run for their data; they lost in almost every test. Telegram's total adds these four up, so a red
total can hide a green account: judge each one by its own line.

**Why the long-hold books stay on beside it:** when following the buyers made little, trend trades made the most. In a
side study, a plain trend rule (new highs and lows of 10 to 100 days on the 20 most traded coins) hardly moved together
with this account: the correlation of their days was +0.11 before July 2020 and +0.06 since 2021. In those months nobody
had looked at, with the same risk split evenly between the two, the growth was x3.94 instead of x1.72 and the fall 36%
instead of 55% (at daily closes, sized once a day). Since 2021 the trend rule alone made far less than this account.

**Tried and left out:** stops from 10% to 50% on longs or shorts (all worse) · targets of up to 50% on longs (worse;
100% and more: no clear difference) · equal sizes (worse) · 15 or 20 coins a side (less profit) · 5 a side (more in the
newest years, the least in 2018 to 2020) · steadying the account by its own swings (no clear gain, worse in 2018 to
2020) · half size after a fall (less profit) · the same signals within a day, held 1 to 24 hours (they do not pay
their costs) · who buys the same coins on Binance's spot market (alone it shows the same thing, which speaks for the
signal; on top of the perps' buyers it helped only until mid 2023) · going against the crowd's long/short ratios (more
until April 2025, x2.2 instead of x5.4 since) · how far a perp trades above its spot price, instead of its funding or
beside it (x13 and x23 instead of x36) · ranking by the funding Hyperliquid itself charges instead of Binance's, or by
Binance's premium by the hour instead of by the minute (each made about a quarter as much), or without any funding (less
than half as much) · nine finer measures of who buys, from big trades only to steady buying (none clearly better in both
halves of the years; the best one, buying that has not moved the price yet, ranked a little better in every period, but
made no more in the bot and fell deeper in 2018 to 2020) · shorting coins listed 8 to 60 days ago (671 listings: no gain
before or after mid 2023).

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
- **Ten months, and what its winners have in common** (studied on 2026-12-30, while it was still the setup on the VM):
  its rules on every month from February to November 2026, all 16 coins, after costs.

| 2026 | Feb | Mar | Apr | May | Jun | Jul | Aug | Sep | Oct | Nov | All ten |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Trades | 563 | 621 | 643 | 710 | 664 | 643 | 663 | 699 | 681 | 630 | 6,517 |
| R each | +0.17 | -0.13 | -0.21 | -0.13 | -0.20 | -0.20 | -0.07 | -0.13 | -0.09 | -0.10 | -0.11 |
| Result | **+$1,117** | -$860 | -$1,370 | -$1,061 | -$1,459 | -$1,405 | -$138 | -$893 | -$630 | -$732 | **-$7,430** |

- **The winners are real, and they are trend rides.** The best 5% of trades made 58% of all winnings, were held 21
  hours on average (a usual trade: 4) and mostly ended on the trailing stop (279 of 326). That is "room to run"
  doing its job.
- **They do not pay for the rest.** 55% of trades ended on the first stop and 32% won. Nine of the ten months
  ended down, and the ten are down before fees too (-$2,088).
- **Its green days are the days the whole market moved far**, about 3 days in 10: on them the 16 coins moved 4.9%
  on average, on red days 2.7%. The fifth of days with the largest moves made +$9,796, all other days lost $17,225.
  Nothing known beforehand told such a day apart. 39 rules were tried (the day before, the week's trend, volume,
  the buyers' rank, funding, BTC, winning streaks, one side only, the long-hold book's side) and none ended above
  zero over the ten months. Shorts alone won in October and November and lost in seven of the other eight months.
- **Where the loss sits:** breakouts of the last hour's range are 4,778 of the trades and -$6,880 of the result.
  They also made February's gain (+$1,067) and lost in each of the nine other months. Pullbacks and reclaims, 957
  trades, ended at +$227: about break-even. With setup 04's stricter entries the same cut still lost in three of
  four periods (see 04 above), so there is no edge in it either.
- **What it teaches:** a running bot does not learn; its rules are fixed, and these rules lose in nearly every
  month. The winning trades show what an edge would look like (a few long rides), not where to find one.
- **How it was run:** October and November are the backtest above. February to September were replayed outside
  GitHub, a month at a time, each month starting without open trades: candidate `setup03` of
  [`research/candidates.yaml`](https://github.com/bIipn/CTMC/blob/8af4d19/research/candidates.yaml) as it was at
  commit `8af4d19`, run as in [one span by hand](../research/README.md).
  The rule tests were scratch scripts and are not in this repo.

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
   it), and add both to the scoreboard. If the new setup is to begin with every account at its starting money,
   give `perps.fresh_start` a new value, such as `"09"` ([what that does](../docs/PERPS.md#trading-setups-now-and-before)).
3. After the deploy, fill in the dates and the old setup's live result. The deploy's own log has it. Before the
   restart, its step *Print the replaced setup's paper results* prints the replaced setup's report from its deploy
   to this one and the last 30 days; after it, *Print what runs now* prints the new engine's status. (Up to setup
   07 one step did all three after the restart, *Print the VM's paper results*.) The report lists every book, then
   goes day by day through the books that are sent to Telegram. The same report, asked for on the VM:

       cd /opt/ctmc
       docker compose exec perps python -m ctmc perps report --start 2026-12-22T16:48 --end 2026-12-23T16:32

   `--start` and `--end` are UTC times: when that setup went live and when it was replaced. The bot's paper
   history stays on the VM through every deploy. A setup that starts from a clean record puts the history before
   it into a folder of its own, `data/perps-archive/before-08/` for setup 08, and the same report reads it there:

       docker compose exec perps python -m ctmc perps report --data-dir data/perps-archive/before-08 \
           --start 2026-12-30T21:59 --end 2026-12-31T23:59
