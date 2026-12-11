# Lessons from two years of trading by hand

What the on-chain record of ~2 years of manual meme-coin trading (2024 – 2026, Solana plus a
little Ethereum / Base / BNB) actually says — and what it does not. Every number below was
rebuilt from raw balance changes and then re-derived by an independent checker. Figures are
rounded and nothing here identifies a wallet: no addresses, no transaction IDs, no trade rows.

> **How to read the tags**
> **Solid** — reproduced from the raw record or read straight from the bot's code.
> **Thin** — a handful of trades; true of the past, weak as a prediction.
> **Winners only** — measured on the ~30 biggest coins of the cycle. No losers in the sample,
> so it can suggest an idea but can never prove one.

---

## 1 · The record

| Activity | Result | Notes |
|---|---:|---|
| Meme coins (main wallet) | **about −$6,700** | on ~$170k of buys (−3.9%) · ~250 buys · ~200 trades · 35% winners |
| Perps | about +$2,600 | 18 round trips on 11 days — too few to call a skill *(Thin)* |
| Airdrop | +$1,000 | a gift, not a trade |
| EVM chains | about −$2,900 | 30 buys · 4 winners of 17 · two tokens that could never be sold |
| Best trade ever banked | under 5x | **zero** trades banked 10x · three banked 2x or more |

Turnover was ~49x the loss. Pool fees and slippage of just 2% of turnover would equal the
whole loss — and by hand they were never measured before a buy.

## 2 · The one fact that matters *(Solid)*

> **Six trades lost about $15,500. The other ~196 trades together made about +$8,800.**

All six were large, and all six were opened in the hours and days right after the account's two
balance peaks (about $5k in June 2024, about $11k in late September 2024).

- The typical buy used **~84% of the idle cash** (about two-thirds of the whole account).
  Sizes ran from under $1 to nearly $9,000 with no rule.
- Both peaks were given back within **1 – 9 days**. Almost nothing was ever taken off the table.
- After the second bust the account sat **empty for 51 days** — exactly while the biggest
  launch wave of the cycle happened.

A net-profitable small-ticket flipper gave everything back in six oversized bets placed
straight after a hot streak. Sizing and profit-locking are the money lesson. Nothing else
comes close.

## 3 · Why the big ones were missed

**The trader** *(Solid)*

- On launch day the account held **under $5 for 14 of 21** eventual winners.
- When it *was* funded it bought something else: only **~3%** of all buying ever went into a
  coin that became a winner. Twice the real runner was tradable for weeks at $10–50M while
  the money went into look-alikes of it.
- The four winners that were touched netted about −$50 together: one bought three days after
  its high and sold at +12%, one bought on the day of its high, one sold eight minutes after
  buying.
- 59% of winning trades were closed within 30 minutes at a median +14%. No runner was ever kept.
- 65 active days in 12 bursts over 525 days. Nobody can watch a 24/7 market by hand.

**The coins** — none of the famous misses started with a celebrity post. Early buyers found
them through launchpad / DEX trending, clusters of proven wallets, AI-agent and caller
accounts, virality outside crypto, and revivals of old tickers.

**The odds** — roughly 0.3% of launchpad graduates were above $1M and 0.05% above $10M on a
2025 snapshot; by late 2026 a third of graduations were bought through in three trades or
fewer. "It graduated" or "it is trending" is not a signal on its own.

## 4 · What the bot would have done (before this rebuild) *(Solid — read from the code)*

| Gap | Effect |
|---|---|
| Only celebrity posts trigger a buy | at most 4 of 30 winners had a watched celebrity behind them |
| Proven-wallet lane switched off, wallet registry ships empty | 24 of 30 had no working trigger |
| Radar only looks at coins under 72 hours old | slow builders and revivals invisible |
| Market cap may be at most 30x pooled liquidity | rejects most organic coins above a few $M (one launchpad pool hits 30x at ~$4–12M) |
| Liquidity-lock rule applied to old coins | mature coins have many independent, unlocked liquidity providers |
| Sell-ability checked with a fixed $50 quote | a larger order was never covered by the cost cap |
| Hack guard | wording rules caught none of 33 real hacked-account posts; only "first coin this account ever posted → quarter size" worked, and a repeat post slipped past it |

## 5 · What the record supports — and what it does not

| Supported *(Solid)* | Checked and **rejected** |
|---|---|
| Hard position cap against the **whole** bankroll | A 2-hour time stop (flips sign with a 4-hour line) |
| Automatic profit lock when equity makes a new high | "Only add above your entry" (added money lost) |
| Cost of getting in *and out* measured at the real order size | Blocking quick re-buys (they made money) |
| Seeing your own record in the situation before an order | A cool-down after every losing sale (flat without two trades) |
| Being present and funded when a wave starts | Time-of-day rules, copycat filters, pair-age rules |

## 6 · What is still unknown *(Winners only)*

- A week after first appearing, 22 of 29 winners still had a double ahead — but buying by
  market-cap milestone was no better than a random day, pullbacks were not a separate edge,
  and volume gave no advance warning.
- Under the bot's exits, entries made more than a day after a coin's creation banked a median
  of ~1x *on winners*. On the full population, which includes every coin that died, it would
  be lower.
- Later legs and revivals do start together on market-wide lows — the one pattern that held
  up against a random-placement test.
- Every winner of the cycle now sits 81 – 99.9% below its high. Nothing is a hold.

**So the rule for anything new is: measure first.** Every coin a lane sees — bought or
skipped, winner or loser — gets recorded with the reason, and followed afterwards. A lane
earns real money only after its own numbers say so.
