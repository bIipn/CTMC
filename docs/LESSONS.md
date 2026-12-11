# Lessons from two years of trading by hand

What the on-chain record of about two years of manual meme-coin trading (Solana plus a little
Ethereum / Base / BNB) actually says — and what it does not. Everything below was rebuilt from
raw balance changes and then re-derived by an independent checker. Results are given as ranges
and ratios only, and nothing here identifies a wallet: no addresses, no transaction IDs, no
trade rows, no dated balances.

> **How to read the tags**
> **Solid** — reproduced from the raw record or read straight from the bot's code.
> **Thin** — a handful of trades; true of the past, weak as a prediction.
> **Winners only** — measured on the ~30 biggest coins of the cycle. No losers in the sample,
> so it can suggest an idea but can never prove one.

---

## 1 · The record

| Activity | Result | Notes |
|---|---|---|
| Meme coins (main account) | **lost about 4% of everything bought** | a few hundred buys · about one trade in three a winner |
| Perps | a gain, about two-fifths the size of the meme-coin loss | too few round trips to call a skill *(Thin)* |
| Airdrop | a small gain | a gift, not a trade |
| Other chains (EVM) | **lost about four-fifths of the money put in** | fewer than one coin in four a winner · about a sixth of the money went into tokens that could never be sold |
| Big wins banked | **none at 10x** | fewer than one trade in fifty banked 2x or more |

Turnover was roughly fifty times the loss. Pool fees and slippage of just 2% of turnover would
equal the whole loss — and by hand they were never measured before a buy.

## 2 · The one fact that matters *(Solid)*

> **About 3% of the trades lost one and three-quarter times what all the others together had made.**

Every one of them was large, and every one was opened in the hours and days right after the
account's balance had reached a new high.

- The typical buy used **more than 80% of the idle cash** (about two-thirds of the whole
  account). Order sizes differed by a factor of more than a thousand, with no rule.
- Each high was given back **within days**. Almost nothing was ever taken off the table.
- After the last bust the account sat **empty for weeks** — exactly while the biggest launch
  wave of the cycle happened.

A net-profitable small-ticket flipper gave everything back in a handful of oversized bets
placed straight after a hot streak. Sizing and profit-locking are the money lesson. Nothing
else comes close.

## 3 · Why the big ones were missed

**The trader** *(Solid)*

- On launch day the account was all but empty for **about two-thirds** of the eventual winners.
- When it *was* funded it bought something else: only **~3%** of all buying ever went into a
  coin that became a winner. More than once the real runner was tradable for weeks while the
  money went into look-alikes of it.
- The few winners that were touched netted roughly nothing together: they were bought late —
  around or after their highs — or sold again within minutes.
- About six in ten winning trades were closed within half an hour, at a median gain in the low
  teens of percent. No runner was ever kept.
- Trading came in short bursts, on roughly one day in eight, with long silences in between.
  Nobody can watch a 24/7 market by hand.

**The coins** — none of the famous misses started with a celebrity post. Early buyers found
them through launchpad / DEX trending, clusters of proven wallets, AI-agent and caller
accounts, virality outside crypto, and revivals of old tickers.

**The odds** — on one public snapshot roughly 0.3% of launchpad graduates were above $1M and
0.05% above $10M; later in the cycle a third of graduations were bought through in three
trades or fewer. "It graduated" or "it is trending" is not a signal on its own.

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

## 7 · What the bot now does about each lesson

| Lesson | What the bot does now |
|---|---|
| A handful of oversized buys, placed right after a high, lost more than everything else made | **Hard position cap**: one coin may hold at most 15% of the tradable bankroll, counted after every size multiplier and minus what the coin already holds. An optional dollar cap per coin sits on top (off by default). A possibly hacked account's coin is capped far lower, at 3.5%. |
| Every high was given back within days; nothing was ever taken off the table | **Profit lock (the vault)**: half of every new high of banked profit is locked and the bot no longer sizes on it. Unlocking takes 72 hours from the request. With real money the bot tells you to move the locked amount out of the trading wallet; it never moves money itself. Deposits, withdrawals and unrealised gains never count as a new high. |
| The cost of getting in and out was never measured before a buy | **Quote at the real order size**: the buy-then-sell cost is quoted at the order's base size, and the order can never be larger than the size that was quoted. A quote refused for too many requests is a skipped buy, named as such, not a "honeypot". |
| The big ones came from places the bot did not watch, and nothing new should trade before it has a record | **Candidate journal and shadow lanes**: every coin every lane sees, bought or skipped, is recorded with the gate that decided it and followed for 30 days afterwards. The two new lanes (proven-wallet clusters without a celebrity, and the trending list) only record: they cannot trade real money in this version. A daily message lists what they would have bought. |
| The only hack signal that worked was "first coin this account ever posted" | That post stays at caution size, now with the hard 3.5% ceiling, and the account stays on caution for a day afterwards. When a watched account (other than a scam watchdog) reports that another one was hacked, that account is blocked or held at caution size for a couple of hours, and nothing is sold. |

None of this loosens a gate. Every rule above can only make an order smaller, later or absent.

## 8 · What is still unmeasured

- **Every discovery lane.** The proven-wallet cluster lane and the trending-list lane have no record yet. Their
  numbers start now, forward only, on the full population each lane sees, winners and losers alike. The test a
  lane must pass before it could ever trade real money is written down in advance in `docs/METRICS.md`; no code
  in this version can promote a lane.
- **The four existing lanes without a finding.** Caller posts, celebrity-name narrative coins, a celebrity's own
  wallet and dip re-entries trade as before. Nothing in the record supports or rejects them. They are labelled
  unproven, and `mode: shadow` turns any of them into record-only.
- **Launch-day gate values.** Most of the missed winners fail today's safety gates on today's figures, but what
  those gates would have said on their first day cannot be rebuilt. The candidate journal measures it forward:
  which gate stopped a coin, and what the coin did afterwards.
- **The vault share.** Locking half of each new high, and waiting three days to unlock, are judgment calls. The
  record supports locking profit; it says nothing about how much.
- **Shadow results are optimistic.** They use sampled prices, not real fills, with no price impact of our own and
  no failed transactions. They can suggest a lane is worth a closer look; on their own they cannot prove it.
