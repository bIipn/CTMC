# Solana market-only paper test

Start in the repository root using the virtual environment and the local, untracked .env described in [PAPER.md](PAPER.md). Set JUPITER_API_KEY and configure the Solana RPC for holder checks. No wallet key is required.

```sh
python -m ctmc run --market-only
```

This process runs until stopped. Use one paper runner per database. Existing paper cash and positions persist. A fresh market-only session starts with $2,000 of simulated capital. Paper limits cap the original cost of a position at 2% and total commitment at 8%. A 3% daily loss triggers an entry pause. Fills, fees and losses are simulated. Losses can exceed the pause threshold.

- Jupiter trends are eligible for automatic simulated entries below $100M circulating market cap. SOL supplies the market guard.
- WIF and FARTCOIN use the configured mint addresses. They previously served as market indicators and could not be bought. This mode separately checks them hourly, even above $100M. It requires a five-minute gain, more buys than sells, and five-minute volume above one twelfth of hourly volume. The other risk and safety checks still apply.
- PumpPortal migrations are research only. X, social engagement and tracked trader signals are off. The bot still investigates related holders and funding history. Incomplete evidence blocks entry.
- See [Telegram controls](PAPER.md#orders-and-controls) for manual simulated orders. Pasting a mint requests a purchase. Use /check ADDRESS for a review only.

## Scheduled private check-ins

Run these from the same working directory as the paper runner.

```sh
python -m ctmc.checkin
python -m ctmc.checkin --send
```

The first command previews the report. The second sends it to the paired private Telegram owner. Run the second command hourly with a single scheduler. A local Codex schedule is separate from this repository. Repeat sends within 45 minutes are suppressed unless health or study completion changes. The check reads a snapshot every time it runs. A heartbeat older than 45 seconds is stale. A healthy heartbeat alone does not prove that every feed is working.

Keep the machine awake and connected while collecting data. Neither the hourly check nor the Python processes can report from a powered-off computer. After a restart, verify process status and resume the runner from the same directory. Historical quotes missed while offline may be unrecoverable.

[The Jupiter quote study](JUPITER.md) has its own process and database. Its hypothetical results are independent of paper positions. The check-in reports observed quotes with missing outcomes counted separately. See the scorecard for the stress case. A positive result on a small sample cannot demonstrate a repeatable edge.
