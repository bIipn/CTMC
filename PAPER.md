# CTMC | Autonomous paper trading

This branch only simulates Solana spot orders. It cannot start the live runner. No private key is needed. A bare Solana mint in the configured private Telegram chat requests an automatic paper purchase. For research only use `/check ADDRESS`.

## Setup

Use Python 3.12 in a virtual environment. Run from the repository root.

```sh
python -m pip install -r requirements.txt
python -m pytest -q -ra
python -m ctmc lanes
python -m ctmc run
```

Copy the relevant entries from .env.example into an untracked .env. Configure TELEGRAM_BOT_TOKEN and set TELEGRAM_OWNER_ID and TELEGRAM_CHAT_ID to your own numeric Telegram ID for a private bot conversation. No Discord fallback in the paper runner. Avoid sharing the bot token or using the same bot with another polling process.

The Jupiter key enables trend discovery and background vetting. The X filtered stream needs authorized API access and X_BEARER_TOKEN. Use a dedicated X application. The runner manages its ctmc-celebs- rules. Wallet tracking requires a populated wallet registry and working Solana RPC. A missing source limits what can be observed. No missing source is evidence of a clean token. A missing required investigation, cap, route or stale evaluation blocks a paper order.

## Orders and controls

- Paste one mint or send `/buy ADDRESS`. A position already held cannot be increased. A message is accepted once, within 30 seconds. After an interruption check positions before retrying.
- `/check ADDRESS` runs research without an order. `/why ADDRESS` reads the latest recorded decision. `/missed` shows up to ten verified skipped runners from the last 30 days.
- `/sell ADDRESS` attempts a full exit. `/sell ADDRESS 50` attempts half. A unique ticker is supported for older clients. Use the exact mint whenever possible.
- `/sellall` pauses entries and reports positions remaining. `/pause` leaves exits running. `/resume` cannot clear a daily-loss halt.
- `/status`, `/positions`, `/profit` show balances and holdings. Logs and estimates are simulated.

The runner applies paper_limits over legacy settings. Maximum cost per coin is 2% of conservative tradable capital, with 8% total, four positions and a 3% UTC daily loss pause. Locked vault profits are excluded. The commitment cap counts original cost until closure. A drawdown can exceed the pause threshold. The pause only prevents new entries.

At $500 a $10 maximum stake and four modeled $0.20 fees use the entire 8% cost budget before slippage. Expect skips. Start a separate clean paper database with starting_usd set to 2000 to exercise larger orders. Existing saved cash takes precedence. Never delete an active database to change balances.

## Research and limitations

PumpPortal migrations, wallet clusters and trending discoveries default to observation. Posts from configured exchange accounts are never order triggers. Listing keywords in other monitored posts are unverified. Posts are from the configured watchlist only. The experimental attention score combines five-minute buy share, liquidity relative to cap, volume acceleration and distinct authors discounted for duplicate text. It does not authorize orders or estimate the probability of profit.

Local paper.sqlite keeps evidence, mentions and milestones. A zero milestone is first usable observation. Subsequent levels are first observed at or above each threshold, up to $100M. For early discovery require the first cap to be below the target and an observation later reaching it. The tracker samples pools, so a crossing between observations may be missed. FDV is separate. No market-wide coverage is implied.

```sh
python -m ctmc journal missed
python -m ctmc.compare
```

The comparison uses the same chronological paper signals at $500 and $2,000, combined and by source. It is a 24-hour cost sensitivity benchmark, with missing or suspect outcomes stressed to zero, a constant entry quote cost and positions valued at cost between decisions. It does not reproduce intraday fills, trailing exits, or live profit. No auto-promotion. Do not infer profitability from fixture tests.

Legacy live broker work is isolated. Interrupted signatures are recorded before broadcast and unresolved fills require reconciliation. This release does not automatically reconstruct missing wallet positions or authorize live trading.
