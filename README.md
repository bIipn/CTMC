[Run Solana paper trading without X or tracked wallets and set up hourly check-ins](MARKET.md)

[Start the Jupiter forward test and open the scorecard](JUPITER.md)

**Paper-only release** | [Setup, Telegram commands and limitations](PAPER.md). Live execution is disabled. The paper limits override the legacy sizing examples below.

# CTMC · Crypto Trade Meme Coins

A Solana meme-coin trader driven by **celebrity hype that real money backs up**.

It buys the moment a watched celebrity posts a coin, or when a coin named after them gets bought by
**proven, high-win-rate wallets**. It runs a full rug, bundle and wallet-connection screen in seconds,
takes its stake back at 2x, and lets the rest ride a profit ladder until the volume or the smart money leaves.

> **Paper mode is the default.** Celebrity coins are the most-rugged category in crypto. Paper-trade for weeks,
> read `python -m ctmc report`, run `python -m ctmc simulate`, and only then risk money you can afford to lose.

> **Live trading works for the first time in this version: run paper first.** Earlier versions carried a wrong
> USDC address, so the real-money path never actually worked. That is fixed, which means the live path is new and
> untested with real money. Run paper first, and run the first-run check under [Setup](#setup).

---

## How it trades

### Entries: three triggers, all celebrity-driven

| Trigger | What happens |
|---|---|
| **A celebrity posts a coin** | **66 accounts** in `celebrities.yaml` (add freely): celebrities, meme-coin **callers**, and scam **watchdogs**. Pushed live from X. Verified by numeric user ID, so a fake or renamed account can't trigger it; a retweet never does. The contract address comes from the text or a pump.fun / Birdeye / Solscan / Jupiter / GMGN link (X shortens every link to t.co; the bot reads where it leads). DexScreener and Photon chart links usually name a pool, not the coin: they count only when a webhook relay sends them written out. |
| **A celebrity's own wallet buys** | As strong as a tweet. Add their known wallets with `kols add --celebrity`. |
| **Celebrity-name narrative** (the Andrew Tate effect) | Any post from a watched celebrity puts them "hot" for 12h. New pump.fun launches and DEX search results named after them or their words ("Top G", "Kekius Maximus") go on a **radar**. A radar coin is bought only once **3+ proven wallets** pile in. A name match alone is never enough. |

Two more sources are watched but, out of the box, **only recorded, never bought**: proven wallets piling into a
coin with no celebrity behind it, and Jupiter's trending list. See [Lanes](#lanes-live-shadow-or-off).

### Lanes: live, shadow or off

Every coin the bot looks at comes from a **lane**: the kind of signal that brought it in. The lane decides
whether the coin can be bought.

| Lane | What brings a coin in | Mode out of the box | Why |
|---|---|---|---|
| `celebrity` | a watched celebrity posts it | live | the primary path |
| `caller` | a watched caller posts it (needs on-chain backing) | live | unproven: kept as before |
| `narrative` | a radar coin named after a hot celebrity, once proven wallets pile in | live | unproven: kept as before |
| `wallet` | a watched celebrity's own wallet buys it | live | unproven: kept as before |
| `dip` | a celebrity-backed coin after a panic flush has run out | live | unproven: kept as before |
| `cluster` | proven wallets buy it within 15 min, with no celebrity post | **shadow** | never measured |
| `trend` | a new coin on Jupiter's 1-hour trending list | **shadow** | only ever measured on winners |
| `other` | a signal the bot cannot place | **shadow** | when in doubt, record only |

- **live** trades through the broker: paper money, unless you start with `--live --i-understand-the-risk`.
- **shadow** puts the coin through the same market, safety, crowd, cost and size checks as a real buy, and the
  hack guard's **source check** (below); it skips the per-post hack checks (scam wording, out of character, first
  day, burst), the leader guard and the protections. It writes the result to the
  [candidate journal](#the-candidate-journal-what-every-lane-saw). It never buys: no cash, no slot, no order.
- **off** ignores the lane: nothing is bought, nothing is recorded.

"Unproven" means no finding supports or rejects the lane. Those four still trade, as before. To make any of
them record-only, set `mode: shadow` for it under `lanes:` in `config.yaml`.

**Discovery lanes** (`cluster`, `trend`, `other`, and any lane you add) **cannot trade real money in this
version**: with `--live` they are always shadow, whatever `config.yaml` says. On paper, `mode: live` together
with `force_live: true` lets one paper-trade at a small size (2% risk, at most 4% of the bankroll per coin,
2 buys a day, one discovery position at a time, never the last free slot). Such a lane buys through the same
rationed queue as the shadow checks below, so it needs `JUPITER_API_KEY` and the candidate journal; without
either it buys nothing. That trades without a record to justify it, and is not recommended.

**Shadow checks are rationed** so they can never slow down a real buy: one at a time, at most one every 30 s
for all lanes together, never while a real buy is in progress and never within 20 s of a watched post. A coin
that waited more than 10 minutes is recorded unchecked instead of being checked late, and at most 100 coins
wait. When many arrive at once (the trending list's first poll after start-up offers dozens), the first
20 or so get checked and the rest are recorded unchecked; all of them are still followed afterwards.

**Shadow checks need the free `JUPITER_API_KEY`.** Without it, shadow coins are recorded unchecked and the
trend lane makes no call at all. The `trend` lane polls once every 5 minutes, offers each coin at most once a
day, and skips stablecoins, wrapped SOL, the leader coins, its own `blocklist` and anything above
`max_mcap_usd` (keeps majors and tokenised stocks out). Its labels `new` / `trend` / `revival` are notes only,
never a filter. While the daily loss limit has stopped the bot (until the next UTC day, whether or not anything
is still held; a restart the same day stays stopped), the trend lane polls and queues nothing (a coin queued
earlier can still be recorded as `budget.stale`).

`python -m ctmc lanes` shows every lane, its mode and its status. The same table prints when the bot starts.
On a fresh checkout without keys it reads:

```
lane       mode     status
celebrity  live     primary path
caller     live     UNPROVEN - kept as before (no finding); `mode: shadow` records without trading
narrative  live     UNPROVEN - kept as before (no finding); `mode: shadow` records without trading
wallet     live     UNPROVEN - kept as before (no finding); `mode: shadow` records without trading
dip        live     UNPROVEN - kept as before (no finding); `mode: shadow` records without trading
other      shadow   0 of 100 would-buy entries, 0 of 45 days (real money: not in this version)
cluster    shadow   INERT: data/kols.json is empty - run `python -m ctmc kols discover` (needs HELIUS_API_KEY)
trend      shadow   INERT: set JUPITER_API_KEY (free) - without it discovery makes no Jupiter call
vault: persistent (data/paper.sqlite) · shadow vets: OFF - no JUPITER_API_KEY
leader mints (never bought): WIF, FARTCOIN
smart-money registry: 0 entries in data/kols.json
```

"N of 100 would-buy entries, D of 45 days" is a shadow lane's progress toward the test in `docs/METRICS.md`
that a lane would have to pass before it could ever trade real money (D is the number of days on which those
entries fell). Nothing is promoted by code in this version. The count only includes entries made under today's
rules: editing the `universe`, `safety`, `checks`, `exits` or `profiles` settings, or the lane's own section,
starts it again from zero. With `--live`, a discovery lane set to `live` shows
`configured live, running SHADOW - discovery lanes cannot trade real money in this version`, and on paper with
`force_live` it shows `UNPROVEN - paper-trading without a record`. An `INERT` status (empty wallet list, no
key) is shown instead whenever it applies.

An old `config.yaml` with `kol.allow_cluster_entries_without_celebrity: true` and no `lanes.cluster` section is
read as "cluster: paper-trade at the small discovery size" (`force_live`, so it also needs `JUPITER_API_KEY` and
the candidate journal); with real money it only records. One line saying so prints at start.

### Hacked accounts, callers and watchdogs

Hacked famous accounts posting scam coins are one of the most common X rugs, so every coin post is checked:

| Defence | Rule |
|---|---|
| **Scam wording** | presale · airdrop · "claim your tokens" · "connect wallet" · Telegram invites · giveaways. Strong → no buy |
| **Out of character** | A celebrity's **first ever** coin post → quarter size, and never more than **3.5% of the tradable bankroll** |
| **First day** | For 24 h after that first coin post: the same coin again → still caution size · a **different** coin within 6 h → account treated as hacked · a different coin later that day → caution size. Accounts that post coins for a living (callers, founders) never get this |
| **Burst** | **2 different coins within an hour** → account treated as hacked for 24h. Callers, who post coins all day (`kind: trader`, their default): the 5th different coin within the hour. `kind: platform` (e.g. `pumpdotfun`): the 2nd. An address with no pool next to a coin that has one (a team wallet, a pool address) is not a second coin; a post whose only address has no pool yet (a coin launched seconds ago) still counts |
| **Admission** | The account itself says "I was hacked" / "I've been hacked" / "not me" / "don't buy" (also typed with a phone's curly apostrophe) → everything it triggered is sold, now |
| **Someone else reports it** | A watched account writes "@x was hacked" (a hack word within 80 characters of the @mention). From a celebrity or an alert source (`SolanaFloor`, `lookonchain`): no buys from @x for 2 h. From anyone else: @x's coins are bought at caution size at most, for 2 h. Such a report **never sells** and never marks the speaker. The same speaker cannot renew it within 24 h. Coins in the report are not bought |
| **Source check** | Narrative, wallet and dip buys now also check the account behind them, when it is known: blocked or hacked → no buy, on caution → caution size |
| **Deleted post** | The trigger post disappears in the first 20 min (hacked posts usually do) → sell, now. A post whose account went locked or suspended, or that is withheld, now counts as gone too (how X words those answers is assumed, not yet seen live). Rate limits and sign-in errors never do |
| **Watchdogs** | ZachXBT, Bubblemaps, RugCheck, PeckShield, CertiK, ScamSniffer: a coin they flag is sold and banned for 7 days; an account they report hacked is treated as hacked for 24 h and everything it triggered is sold |

Every block and caution a report sets is logged as a `HACK` line with the speaker and the start of the post, and
reaches your phone. **`/unblock HANDLE`** on Telegram clears the block, the caution and the hacked mark for that
account, in the running bot and in its saved state. It keeps the account's coin-post history and the 24-hour lock
on the speaker, so the rules above still apply to its next post: a burst marks it hacked again, and so does a coin
it never posted before within 6 hours of its first coin post ever. From 6 to 24 hours after that first post, such
a coin gets caution size, not a hacked mark. The same speaker cannot report the account again until its 24 hours
are up. An account whose saved hack state cannot be read stays blocked until you `/unblock` it.

**Limits, honestly:**
- The vague phrases ("don't buy", "not me", "fake coin") still count as the account's **own** admission, even
  when it was warning about someone else. It is then treated as hacked and its positions are sold. `/unblock`
  clears the mark; what was sold stays sold.
- The same goes for "lost access", "hacked my", "someone got access" and "my account was hacked", even when the
  post is about another account ("@x lost access to their account") or quotes someone else.
- A report must @mention the account. "Our CEO's account was compromised" is not caught.
- A report is not read for meaning: "@x was NOT hacked" counts as a report against @x.
- The deletion watch catches fast deletions only. In the public incident sample most removals came later than
  20 minutes. `postbuy.deletion_watch_minutes` can be raised, at the cost of more X API reads.
- A collapse can be faster than any check. Size is the real defence: the caution limit and the cap per coin.

**Callers** (meme-coin accounts) never trigger a buy on their own word. A call counts only with **on-chain backing**:
the caller's own wallet holds the coin, or proven wallets do. If their wallet already **sold** it, they're dumping on
followers, so the bot skips it. Caller trades are half size. Every proven, followable KOL with an X account is
watched as a caller automatically, so their wallet record decides how much their posts count.

Optional per account in `celebrities.yaml`: `kind: person | trader | platform` (default: callers are `trader`,
everyone else `person`). It only sets the burst limit above.

### Checks: all at once, 4-second limit, no data = no trade

| Check | What it rejects |
|---|---|
| **Market (every DEX pool summed)** | Thin liquidity, low volume, market cap far above liquidity |
| **Round-trip quote** | Coins you can't sell (honeypots), hidden taxes, losing more than 8% buying and selling straight back. Quoted at the order's real size (below) |
| **Rug screen** (rugcheck) | Mint or freeze authority live, Token-2022 traps, LP not locked, whale or top-10 concentration, big dev bag, serial launchers, bundles. The LP lock is read from the deepest pool paired with SOL, USDC or USDT that holds at least `safety.lp_min_pool_usd` of liquidity (5,000 by default); no such pool = no buy (bonding curves of early coins are exempt). A report that cannot be read, or that lacks its holder list or holder count, = no buy |
| **Bubble map** | Top holders funded by the same wallet (>12%), wallets linked to the dev (>5%) |
| **The crowd** (insurance) | A **copy-trade wave**: fast-flip KOLs just bought and it's already +25% in 5 min, so we'd be their exit liquidity. Or **proven wallets selling into the hype**. |
| **Costs** | Fees + slippage would eat >8% of the position (size is raised, within the cap and the quoted size, if that fixes it) |
| **Leader guard** | SOL / WIF / FARTCOIN dumping, or their price feed gone quiet |
| **Protections** | Kill switch on, paused after anomalies, coin cooldown, daily caps, a celebrity benched for a poor record |

**The round trip is quoted at the real order size.** The bot asks Jupiter what buying and selling straight back
would cost at the lane's base order size (the largest base size of any profile, inside the cap; never less than
`checks.round_trip_usd`, $50). At the default $500 bankroll that is $50, as before; at a larger bankroll the
quote grows with it. **The order can never be larger than the size that was quoted.** A quote refused with
"too many requests" is logged as `quote rate-limited — skipped`, not as a possible honeypot. Either way, no buy.

### Position size

The base is the **tradable bankroll**: cash plus open positions (each at the lower of what it cost and what it
is worth now), minus the money locked in the [vault](#the-vault-profit-you-keep).

10% of the tradable bankroll, then adjusted:
- ×1 to ×2 for proven wallets already holding it (it can make up for the cuts below, but never lifts the
  order above the quoted size)
- ×½ or ×¼ if it already pumped 300%+ or 1000%+ this hour
- ×½ for a celebrity with a weak record
- **Early coins** (under $1.5M market cap) start at 4% and use early-coin rules. pump.fun bonding curves are exempt from the LP-lock check, because a bonding curve can't be pulled.

Then the hard limits, in this order:
- **Cap per coin: 15% of the tradable bankroll** (`bankroll.max_position_pct`), after every multiplier,
  minus what the coin already holds. `bankroll.max_position_usd` adds a dollar cap (0 = off).
- A possibly hacked account (caution): at most **3.5%** (`hackguard.caution_max_pct`), fees included.
- 30% of the tradable bankroll always stays in cash (`reserve_pct`).
- Never above the quoted size. Orders under $5 (`bankroll.min_order_usd`) are not placed.

If a first coin post could never be bought at your bankroll (the caution limit is too small for the fees), the
bot warns at start.

### The vault: profit you keep

1. Each time the bot's **banked profit** (closed trades and sold parts, after fees; open coins at the lower of
   cost and price) makes a new high, **half of the step is locked** (`vault.sweep_pct`), checked after every
   sale. When that half would be under $10, it waits for a later sale.
2. Locked money stays in the account; the bot just stops sizing on it. A deposit, a withdrawal, an unrealised
   gain or a climb back to an old high never locks anything.
3. `python -m ctmc vault release USD` unlocks money, but only **72 hours later**; `vault cancel` stops it.
4. **With real money** the bot never moves money. Its `VAULT` message says how much was locked. Taking it out
   is optional: locked money can stay in the wallet, the bot does not size on it. To take it out: **stop the
   bot**, move that amount out of the trading wallet yourself, run `python -m ctmc vault moved USD --live`, then
   start the bot. It reads the wallet only at start-up, so `vault moved --live` refuses while a live bot is
   running (a bot that stopped without saying so clears after 3 minutes, or 3 status ticks if those are
   longer). Keep to that order; it works for unlocked money too. On a restart the same UTC day, the bot counts
   the reported amount as a withdrawal, not a trading loss, as far as its cash fell while it was stopped. Money
   that left before a restart that came ahead of `vault moved`, or that leaves after it was reported, counts as
   a loss that day: the daily loss limit can stop new buys until the next UTC day (the safe side). If a `vault
   moved` reaches a running bot anyway, it buys nothing more until you restart it. If you move money out without
   running `vault moved`, the bot still counts the locked amount as locked: when cash falls below it, buys stop
   until you run it; otherwise it trades on less, and a restart the same day counts the money as a loss. Nothing
   checks that the money really left: `moved` is your word.
5. **On paper** nothing can leave the account, so `vault moved` simply unlocks that amount at once.

`python -m ctmc vault` (add `--live` for the real-money account) shows what is locked, the profit high, what is
waiting to unlock and the latest entries. Telegram `/status` ends with the vault lines: first
`Vault: locked $X · tradable $Y · cap per coin $Z`, then any warnings and waiting unlocks.

### Exits: your ladder plus protection

| When | Action |
|---|---|
| **2x** | Sell exactly what you put in. The rest is free. |
| **10x · 30x · 50x · 100x · then every 2x** | Sell half of what's left |
| **1000x** | Sell the rest |
| **Profit floors** | Peaked 10x → never below 6x · 30x → 21x · 100x → 75x · 300x → 240x |
| **Volume dies** / **buys dry up + heavy sells** | Sell everything |
| **Smart money decoded** | A proven wallet bailing early → sell half · most smart money gone → sell all · a celebrity's wallet sells → sell all now. Scalpers' sells are ignored. |
| **Rug watch** (live) | Liquidity pulled, dev selling, or whales dumping → sell all now |
| **Leader crash** | SOL / WIF / FARTCOIN −4% in 5 min → sell all |
| **Backstops** | −30% before 2x · −50% from peak after 2x · no 2x within 24h |
| **After-buy checks** | The tweet isn't catching on (engagement vs that celebrity's usual), or Grok calls the hype fake → sell half |

Exits that must land retry with rising slippage, widening only when the failure really was slippage.

### Fees & slippage: counted everywhere

- Every buy and sale pays its **network fee** (priority + base + any Jito tip). Live fees are read from the chain; paper charges an estimate.
- **Every profit figure is net**: positions, the journal, per-celebrity scorecards, the report.
- **The 2x sale recovers your stake *plus every fee paid***, so the free bag is actually free.
- A ladder half worth **under $4 is skipped**, because the fee would eat it.
- Before buying, the **buy-then-sell round trip at the order's size** must cost ≤8%, and **fees + slippage over the trade's life** must stay ≤8% of the position.

## The candidate journal: what every lane saw

Nearly every coin a lane looks at is written down, bought or not: the decision (bought, would have bought, or
skipped), the gate that stopped it and every other gate it failed, the market and safety figures at that moment,
the quoted round trip and the size it would have had. It goes to `data/paper-candidates.sqlite` (with real money
`data/live-candidates.sqlite`), never into the trading database, and it is written after the decision, so it
never holds up an order.

- One **first sighting** per lane and coin in 30 days. The same coin from the same lane with the same result
  inside 60 minutes is one entry.
- Each first sighting is **followed for 30 days** with DexScreener prices: every 30 s at first, every 4 hours
  by the end. For coins a lane would have bought, the price path is kept and, at the end, **the bot's own exit
  rules are replayed over it**.
- A record with gaps, from a doubtful pool, or not looked at yet is **incomplete**: shown in every table, never
  averaged in.
- At most 1,500 new coins a day are recorded; beyond that they are only counted, and `python -m ctmc journal`
  says how many.
- Shadow results are **optimistic**: sample prices instead of real fills, no price impact of our own, no failed
  transactions. The replayed-exits figure always carries the label `[sample fills: optimistic]`.
- **Not recorded:** on every lane, a leader coin, and anything while buys are stopped by the daily loss limit
  or by a `vault moved` that reached a running live bot (the `trend` lane does not even poll then); a coin
  already held, on every lane except `trend` (which records it); a coin being bought, on every lane except
  `cluster` and `trend` (which record it); the coins the `trend` lane leaves out (see above); lanes set to `off`;
  new coins past the 1,500-a-day cap (only counted); and everything when the journal is switched off
  (`journal.enabled: false`) or its file cannot be opened. Three exceptions: a post saying an account was hacked
  records a `hack.report` row for each of the first two addresses it names, whatever the coin and even while
  buys are stopped;
  a coin queued for a shadow check before buys stopped is still recorded as `budget.stale` when its wait runs
  out; and a coin whose checks were already under way when buys stopped is recorded with the stop as its
  reason.

```bash
python -m ctmc journal [--days 30] [--lane trend] [--live]   # base rates per lane and per gate
python -m ctmc journal missed [--min-mult 3] [--days 30]     # skipped coins that ran, and what the same gate kept out
python -m ctmc journal --mint <mint>                         # every look the bot took at one coin
```

`python -m ctmc journal` looks back 30 days and prints, per lane: coins seen, fully checked, would-buy, the share
incomplete, the share dead within 24 h, at 2x or more, at 10x or more, and for finished would-buy coins what the
exits banked on average (with and without the single best coin). Per gate: how many coins it refused, how many it
refused **alone**, and of those how many later ran to 3x and how many died within 24 hours. `journal missed` lists
skipped coins that later reached `--min-mult` (3x), the gate that stopped each, and how many coins that same gate
alone kept out that died within 24 hours. `--mint` searches the coin's whole record unless `--days` is given, and
ignores `--lane`. Neither command uses the network or changes anything.

Two numbers differ on purpose: the would-buy column of `python -m ctmc journal` counts complete records only,
while the "N of 100" in `python -m ctmc lanes` counts every would-buy entry under today's rules. A coin recorded
in the last 24 hours counts as alive in the "dead within 24 h" shares.

**Daily digest.** Once a day, for the previous UTC day (at start-up and a minute after each UTC midnight), the bot
sends one message about its shadow lanes: coins seen, which ones it would have bought (up to 10 names), how many a
single gate blocked and which gate most often. It ends with `Unproven lanes - not orders. Cap per coin if one were
live: $Z.` That last figure tells a reader roughly how large the bankroll is, so the digest goes to your own
Telegram chat only, not to Discord; `VAULT` and `HACK` messages do the same. With no Telegram set up they go to
the Discord webhook instead (keep that channel private). Turn it off with
`notify.shadow_digest: false`. A day counts as sent even when no channel is set up or the send fails, so a
broken channel never repeats it at every restart.

## Smart money (KOLs): insurance, not copy-trading

The bot never copies a KOL. It reads **the whole crowd**, hundreds to thousands of wallets, as insurance on a
celebrity trade: how many proven wallets hold the coin, who bought and sold in the last hour, and the net money flow.

- **Fast-flippers** (hold for seconds, thousands of trades a week) farm their copy traders. They're streamed only as a
  **warning sign**. If they just bought and the coin is already pumping, it's a copy-trade wave and the bot sits it out.
- **Discovery grows the list automatically:** `kols discover` mines today's trending winners for wallets that made money
  on **several different** coins, scores each on its full history, and keeps the real ones. Run it daily; it compounds.
- **Scale:** with a Helius plan that includes enhanced websockets (not the free plan), one subscription covers many
  wallets. Otherwise standard subscriptions are split across connections. What the crowd holds is saved, so it survives restarts.

```bash
python -m ctmc kols import            # pull KOL wallets + stats from kolexplorer.com
python -m ctmc kols discover          # find repeat-winner wallets from trending coins (Helius)
python -m ctmc kols list              # who counts, and why
python -m ctmc kols score <wallet> --name X   # score any wallet from its own on-chain swaps
python -m ctmc kols add "Name" <wallet> --x handle --celebrity
```

Every wallet is judged on two questions:
- **Do they actually make money?** Win rate, realized PnL, sample size.
- **Can we follow them?** Median hold time. Most leaderboard KOLs hold for **seconds**, which makes them bots to us, so they're marked *unfollowable* and ignored. Fame counts for nothing: a famous name with a 39% win rate is marked *no edge*.

**How many wallets can be followed (an estimate, not measured).** The wallet tracker opens one subscription per
wallet (100 per connection) and looks up every transaction it sees. On the Helius free plan (1M credits a month,
10 requests a second) that is about 33,000 looked-up transactions a day in total: roughly 300 wallets at 100
transactions a day each, or 1,000 wallets at 33 a day each. Active traders exceed that, so **hundreds of wallets
look feasible on the free plan, and thousands probably need a paid plan**. This comes from the published pricing
only; connection and subscription limits were not measured. The `cluster` lane sees nothing until the wallet list
is filled (`kols import` or `kols discover`).

## Setup

```bash
pip install -r requirements.txt
pip install solders                    # live trading only
cp .env.example .env                   # fill in your keys
```

| Key | For | Cost |
|---|---|---|
| `X_BEARER_TOKEN` | Instant tweets (filtered stream), ID lookups, engagement check | X API plan with filtered stream |
| `WEBHOOK_SECRET` | Cheaper: a tweet-alert service POSTs to the bot | Depends on the service |
| `SOLANA_RPC_URL` | Speed, bubble maps, live wallet tracking (Helius / Triton) | Free tier possible |
| `HELIUS_API_KEY` | Wallet discovery + scoring, and the `cluster` lane's wallet list. See the capacity estimate above | Free tier: hundreds of wallets (estimate) |
| `JUPITER_API_KEY` | Prices, quotes, swaps (`api.jup.ag`; free tier is 60/min). **Strongly recommended:** without it the price feed alone uses the whole keyless allowance, so the celebrity lane's own cost quote can be refused (a skipped buy), every shadow check is off and the `trend` lane is inert | Free |
| `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` | Alerts + remote control from your phone | Free |
| `XAI_API_KEY` | Grok's after-buy hype review | Paid |
| `WALLET_PRIVATE_KEY` | Live only. Use a dedicated hot wallet. | — |

**First-run check.** Before anything else, run the check once on a well-known public coin, for example WIF:

```bash
python -m ctmc check EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm
```

It confirms that the bot reads today's answers from DexScreener, rugcheck and Jupiter correctly. Look at three
lines: the liquidity line lists pools (DexScreener), the `measured:` line shows numbers (the rugcheck report), and
the `round trip at $…` line shows a percentage (the Jupiter quote). `quote rate-limited` means try again in a
minute; set `JUPITER_API_KEY` first if you have it. The YES / NO at the top does not matter here: WIF is a
leader coin the bot never buys anyway. (On other coins the YES / NO counts the round trip as the bot does: no sell
route, a rate-limited quote or a cost over the limit makes it NO.)

Two things a WIF check cannot show are still assumptions:
- **The name rugcheck gives a bonding curve.** Run `check` once more on a coin still on its pump.fun bonding
  curve whose `rules:` line says `early`. If its rug-screen reasons complain about the LP
  (`only …% of LP locked/burned`, `no pool with at least …` or `no market / LP data`), the bot does not
  recognise the curve and refuses such coins (the safe side) until the right name is added to
  `lp_exempt_market_types` under `profiles: early:` in `config.yaml`.
- **The units of the developer's balance.** The output cannot show them. If they differ from what the bot
  assumes, the developer's share reads too low, and only the creator's own entries in the holder list still count.

## Commands

```bash
python -m ctmc run                                    # paper trading, live dashboard
python -m ctmc run --live --i-understand-the-risk     # real money
python -m ctmc check <mint>                           # every metric + YES/NO for one coin, safety facts, round trip
python -m ctmc test-tweet "<text>" --as elonmusk      # what the bot would do with a tweet
python -m ctmc report [--days 30]                     # performance by celebrity, exit rule, profile
python -m ctmc simulate --compare                     # time machine: replay your exits 10,000x
python -m ctmc pause | resume                         # kill switch (also /pause, /resume on Telegram)
python -m ctmc lanes                                  # each lane: its mode, why it is inert, how much record it has
python -m ctmc journal [missed]                       # every coin the lanes saw (see the candidate journal)
python -m ctmc vault [status]                         # locked profit: what is locked and waiting
python -m ctmc vault release <USD> | cancel           # unlock after 72 h | cancel waiting releases
python -m ctmc vault moved <USD>                      # you moved locked money out (bot stopped)
python -m pytest                                      # run the whole test suite (offline)
```

`report`, `simulate`, `pause`, `resume`, `lanes`, `journal` and `vault` take `--live` to read the real-money files
instead of the paper ones.

**Telegram:** `/status` `/profit` `/pause` `/resume` `/sellall` `/sell SYMBOL` `/unblock HANDLE`. Only your chat ID
is accepted. `VAULT` and `HACK` messages always reach you, whatever `notify.kinds` lists: in your Telegram chat,
or on the Discord webhook when Telegram is not set up.

## Perps paper desk

A second, separate process trades perpetual futures, long and short, around the clock, **on paper only**: it never
signs or sends an order and reads no wallet or exchange key, and `perps run` refuses `--live`. Several books trade
16 coins on the same signals in their own simulated accounts, and a shadow run measures every filter. Beside them one
account follows the buyers: once a day it ranks the 100 most traded coins and holds ten long and ten short. The hourly
desk report (`python -m ctmc.checkin`) shows the results. What runs now and how each version did:
[setups/README.md](setups/README.md).

```bash
python -m ctmc perps run                              # the 24/7 paper desk (one runner per data directory)
python -m ctmc perps status [--probe]                 # heartbeat, books, feeds; --probe: which venues answer here
python -m ctmc perps report [--days 30]               # each book in R, and how the losers ended
python -m ctmc perps download --symbols BTC,ETH,SOL --start 2024-01-01 --end 2025-01-01 --dest ~/ctmc-history
python -m ctmc perps backtest --data ~/ctmc-history --start 2024-01-01 --end 2025-01-01   # off the VM
python -m ctmc perps parity [--days 7]                # does a replay of the stored data decide the same?
python -m ctmc perps compare --mine ~/exports/trades.csv   # your own trades beside the books, terminal only
```

Operator guide (running it locally and on the VM, the checks before the first start, backtests,
troubleshooting): [docs/PERPS.md](docs/PERPS.md). Design contract: [docs/PERPS_SPEC.md](docs/PERPS_SPEC.md).

## Crash-safe

Everything lives in `data/paper.sqlite` or `data/live.sqlite`: positions with ladder progress, every fill, the
event journal, protection locks, the vault and its ledger, equity snapshots and recorded price paths. A restart
picks up exactly where it left off, including the start-of-day equity for the daily loss limit and a halt it
caused. The candidate journal has its own file next to it (`data/paper-candidates.sqlite` or
`data/live-candidates.sqlite`). In live mode the wallet wins: positions are reconciled against on-chain balances before any buy. Live swaps are recorded
before sending, re-broadcast until they land or provably expire, and never re-sent on a mere timeout, which is
how bots sell the same bag twice.

## Honest limits

- **Snipers are faster.** Bots with no checks buy in under a second. This bot spends 2–4 seconds checking, on purpose.
- **Most celebrity-launched coins get rejected.** Their teams usually hold too much supply. That's the safety rules working.
- **More coins are rejected than before.** The safety report is now read correctly, so real concentration, LP and
  dev figures reach the gates for the first time. `python -m ctmc journal --lane celebrity` shows which gate. No
  gate was loosened to make up for it.
- **The new lanes prove nothing yet.** `cluster` and `trend` only record. Their numbers come from sample prices,
  not fills, and the trending list is itself a filter (coins already moving), so its figures describe "coins on
  the list", not every launch.
- **The at-size quote can turn down thin early coins** at a large bankroll: an early coin is quoted at the
  normal base size although it would be bought at 4%. The journal records how often.
- **The four unproven lanes** (`caller`, `narrative`, `wallet`, `dip`) trade as before, with no evidence either way.
- **Followed prices can go missing.** When many coins are held or backed at once, the price checks of the
  candidate journal get less room; those records show as incomplete instead of flattering the figures.
- **The time machine is only as good as its paths.** Synthetic paths show how the rules interact, not what you'll earn.
  Real paths are recorded automatically while you trade.
- **Long losing streaks are normal.** A few big winners pay for many small losses. The protections pause on anomalies
  (rugs, crashes, instant stop-outs), not on ordinary losing streaks.
- **Speed is your setup.** A paid RPC and a server near Solana validators matter more than anything in the code.

## Where things live

```
ctmc/
  feeds/       twitter (X stream, webhook) · pumpportal (new launches) · cex (Binance leader prices)
  data/        market (all DEX pools, Jupiter prices, round-trip quotes, price marks)
  safety/      checker (rugcheck rules) · clusters (bubble map) · rugwatch (post-buy, real time)
  kol/         registry · importer (kolexplorer) · scorer (on-chain) · tracker (live wallets) · signals
  signals/     narrative · flow · leader · hype (Grok) · postbuy · hackguard
  strategy/    engine (the brain) · ladder
  execution/   broker (paper, Jupiter live)
  lanes/       trend (the trending-list lane) · the lane table, the daily digest
  bankroll.py  cap per coin, reserve, slots, lane modes, the vault
  pacing.py    call counting per data source; the queue every shadow check waits in
  candidates.py · outcomes.py · jstats.py    the candidate journal, the 30-day follow, its tables
  constants.py · storage.py · protections.py · notify.py · report.py · simulate.py · runner.py
docs/METRICS.md   every metric from the 16 researched repos, what is now measured, the frozen lane test
docs/LESSONS.md   what trading by hand taught, and what the bot now does about it
```
