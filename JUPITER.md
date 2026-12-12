# Testing CTMC with public Jupiter prices

## Run without keys or a wallet

Use Python 3.12 and install requirements.txt in a virtual environment. From the repository root, use one collector at a time.

```sh
python -m ctmc.forward --minutes 1510 --output data/jupiter-study.html
```

This is a foreground, read-only quote study. Keep the terminal and computer awake. The first hour collects new observations from the 1-hour trending list, then follows them through the last 24-hour measurement. Ctrl+C stops collection. Launching the command again reuses the same SQLite file. A bare invocation takes a single sample and checks any due exits. It does not run an ongoing service.

In another terminal, with the same environment, generate an HTML snapshot or inspect JSON.

```sh
python -m ctmc.scorecard --audit
python -m ctmc.forward --report
```

Open data/jupiter-study.html. Run the scorecard again to refresh it. The optional audit requests a time-stamped static RugCheck assessment for each new mint. It does not change the study population. Unknown checks and failed liquidity tests should never be interpreted as clearance.

Use `--mint ADDRESS` with the collector instead of the trending list to observe an explicit Solana mint. This is a separate research input from private Telegram orders. The first recorded source owns the observation. All sources share a four-entry rolling 24-hour sample limit and two-entry per scan limit. The small standalone study is for measuring feed quality and quote outcomes. It neither routes orders nor touches the paper bankroll.

## What the numbers mean

- At first sight, screen for $20K to below $100M circulating cap, $75K or more liquidity, 200 holders, organic score at least 60, top-holder concentration at most 30%, revoked authorities and no Jupiter suspicious flag. This study includes non-meme assets if they meet the screen. Jupiter verification is displayed separately.
- Sample fresh prices and a 40 USDC quote, then request a reverse quote for the exact quoted token units. Only track cases within the immediate cost bounds. The 40 USDC scenario corresponds to 2% of a hypothetical $2,000 balance. It is unrelated to the default $500 paper bankroll.
- At five minutes, one hour and 24 hours, independently re-quote that quantity. Treat 24 hours as the primary research horizon. Never sum across horizons. A 180-second grace period handles short outages. An unobserved exit after that is a modeled complete loss when the collector resumes, flagged separately. A stopped collector cannot recreate historical quotes.
- Per trial net = reverse quote × 0.997² − 40 − 0.40 USDC. The two adverse-price adjustments and two 0.20 network charges are assumptions. Quotes are indicative. SOL comparison uses its raw price return. A zero or negative outcome counts against the strategy. Check performance with the largest win removed.
- Screens, thresholds, quote fees and assumed latency are hypotheses. Freeze them before a holdout period. Record losses, days without signals, skips and missing data. Treat early results as exploratory. Compare across independent days and market conditions before drawing conclusions.

## What the full paper trader needs

`python -m ctmc run` uses a separate store and its own stricter safety and portfolio checks. It requests [Token V2](https://developers.jup.ag/docs/tokens), [Price V3](https://developers.jup.ag/docs/price) and wallet-free [Swap V2 quotes](https://developers.jup.ag/docs/swap). The price feed and paper quotes use api.jup.ag. No taker, signing or execution in this path. Market entries must agree with a DEX price within 5%. Unconfirmed revocations, suspicious flags and unavailable evidence block entry. Its paper fill model still estimates network fees and pool impact. It does not book the entire standalone study as paper trades.

- JUPITER_API_KEY enables full-runner trending and background checks. The standalone study uses keyless endpoints. Avoid competing collectors on the same keyless connection.
- A reliable SOLANA_RPC_URL is important for holder history. Helius and a populated registry are needed for the corresponding wallet features.
- X_BEARER_TOKEN and filtered-stream access are for X monitoring. TELEGRAM_BOT_TOKEN and matching private TELEGRAM_CHAT_ID and TELEGRAM_OWNER_ID are for personal controls. Store these locally in .env. Do not supply a wallet key.
- `python -m ctmc report` and `/profit` show closed results by entry source. Pasted Telegram purchases are manual picks, even when exits are automatic. Net is after modeled fees. Ratios use the sum of stakes, not account returns. Open risk still matters. Rebuys preserve earlier trades from this version onward. Previously overwritten trade-level history cannot be recovered from totals alone.
