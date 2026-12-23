# Trading setups

Every setup the paper bot has traded with: its settings, when it ran, and how it did. All of it is paper money.
The setup trading now is [`config.yaml`](../config.yaml). An older one is copied here when it is replaced.

## Scoreboard

| Setup | On the VM (UTC) | Commit | Live result | Backtest, Oct to Nov 2026 |
|---|---|---|---|---|
| **04 · Patient** | not deployed yet | see `config.yaml` | not started | 598 trades · -0.11R each · **-$805** (16 coins) |
| [03 · Room to run](03-room-to-run.yaml) | 2026-12-23 16:32 to next deploy | `0a4b744` | not recorded yet | 1,311 trades · -0.09R each · **-$1,361** (16 coins) |
| [02 · One-minute](02-one-minute.yaml) | 2026-12-22 16:48 to 2026-12-23 16:32 | `7e66ba2` | not recorded yet | 1,714 trades · -0.21R each · **-$3,857** |
| [01 · Five-minute](01-five-minute.yaml) | 2026-12-21 14:47 to 2026-12-22 16:48 | `1649022`, `fd25d32` | not recorded yet | 279 trades · -0.20R each · **-$655** |

Live and backtest results are never mixed. "Not recorded yet" means nobody has read the VM's own record into this
page. R is the amount a trade risks; -0.20R means it lost a fifth of its risk on average, after fees. "To next
deploy" becomes a time once the next setup is on the VM. Results are for the `base` book.
Setups 01 and 02 traded 8 coins.

## What each setup did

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

## When a new setup replaces this one

1. Copy `config.yaml` to `setups/NN-name.yaml`, with the archive line at the top and its `symbols` written out.
2. Put the new settings in `config.yaml` and add both to the scoreboard.
3. After the deploy, fill in the dates and read the old setup's live result on the VM:

       cd /opt/ctmc
       docker compose exec perps python -m ctmc perps report --start 2026-12-22T16:48 --end 2026-12-23T16:32

   `--start` and `--end` are UTC times: when that setup went live and when it was replaced. The bot's paper
   history stays on the VM through every deploy.
