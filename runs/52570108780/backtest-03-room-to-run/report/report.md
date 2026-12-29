# Perps backtest · paper only

Period: 2026-12-23 16:32 UTC to 2026-12-29 00:00 UTC (seam 2026-12-22 00:00 UTC) · venue binance · symbols BTC, ETH, SOL, DOGE, kPEPE, WIF, FARTCOIN, TRUMP, HYPE, ZEC, XRP, NEAR, PUMP, ENA, ONDO, WLD · decisions on 1m bars

events: fixed windows (entries only), event exits off: no calendar

Inputs the backtest lacks compared with live: news, order book, liquidations, polymarket.

- BTC: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes
- ETH: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes
- SOL: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes
- DOGE: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes
- kPEPE: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 15
- WIF: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 23
- FARTCOIN: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 34
- TRUMP: 8640 1m bars, 0 empty minutes confirmed, 1440 gap minutes; files not listed yet: 1d 35
- HYPE: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 39
- ZEC: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes
- XRP: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes
- NEAR: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes
- PUMP: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 38
- ENA: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 26
- ONDO: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 23
- WLD: 10080 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 17
- Missing or damaged files (real gaps, entries blocked around them): 17
  - BTC funding: monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2026-12.zip
  - ETH funding: monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2026-12.zip
  - SOL funding: monthly/fundingRate/SOLUSDT/SOLUSDT-fundingRate-2026-12.zip
  - DOGE funding: monthly/fundingRate/DOGEUSDT/DOGEUSDT-fundingRate-2026-12.zip
  - kPEPE funding: monthly/fundingRate/1000PEPEUSDT/1000PEPEUSDT-fundingRate-2026-12.zip
  - WIF funding: monthly/fundingRate/WIFUSDT/WIFUSDT-fundingRate-2026-12.zip
  - FARTCOIN funding: monthly/fundingRate/FARTCOINUSDT/FARTCOINUSDT-fundingRate-2026-12.zip
  - TRUMP 1m: daily/klines/TRUMPUSDT/1m/TRUMPUSDT-1m-2026-12-28.zip
  - TRUMP funding: monthly/fundingRate/TRUMPUSDT/TRUMPUSDT-fundingRate-2026-12.zip
  - HYPE funding: monthly/fundingRate/HYPEUSDT/HYPEUSDT-fundingRate-2026-12.zip
  - ZEC funding: monthly/fundingRate/ZECUSDT/ZECUSDT-fundingRate-2026-12.zip
  - XRP funding: monthly/fundingRate/XRPUSDT/XRPUSDT-fundingRate-2026-12.zip
  - NEAR funding: monthly/fundingRate/NEARUSDT/NEARUSDT-fundingRate-2026-12.zip
  - PUMP funding: monthly/fundingRate/PUMPUSDT/PUMPUSDT-fundingRate-2026-12.zip
  - ENA funding: monthly/fundingRate/ENAUSDT/ENAUSDT-fundingRate-2026-12.zip
  - ONDO funding: monthly/fundingRate/ONDOUSDT/ONDOUSDT-fundingRate-2026-12.zip
  - WLD funding: monthly/fundingRate/WLDUSDT/WLDUSDT-fundingRate-2026-12.zip

## Books

R per position after fees, slippage and funding comes first; dollars beside it. A book is judged only with at least 100 positions and 30 losses.

### base

- Expectancy: **-0.28R** per position (95% interval -0.56R to +0.13R); -$3.38 per position
- Verdict: judged (119 positions, 82 losses, win rate 29%)
- Viable: no (gross -13.8 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 83% of the positive net (concentrated)
- Net -$402.30; at 1.5x slippage -$435.67; at 2x -$469.05
- Max drawdown $329.28 (22.0%, equity); liquidations 0; fees $102.09; funding paid +$0.00
- Skips: bias 6059, used 2898, regime 2498, room 2463, structure 1478, replayed 1440, event 493, symbol_open 393

### loose

- Expectancy: **-0.24R** per position (95% interval -0.54R to +0.18R); -$2.86 per position
- Verdict: judged (138 positions, 88 losses, win rate 34%)
- Viable: no (gross -9.5 bps vs costs 17.0 bps per position)
- Concentration: ETH carries 64% of the positive net (concentrated)
- Net -$394.90; at 1.5x slippage -$434.47; at 2x -$474.05
- Max drawdown $412.92 (33.0%, equity); liquidations 0; fees $122.57; funding paid +$0.00
- Skips: bias 6061, room 5296, used 2889, replayed 1440, score 707, symbol_open 676, event 493, max_open 219
- Against base: base took 80 it refused (mean -0.26R); it took 99 base did not (mean -0.21R)

### score70

- Expectancy: **-0.12R** per position (95% interval -0.51R to +0.14R); -$2.09 per position
- Verdict: too early to tell (42 positions, 23 losses, win rate 42%)
- Viable: no (gross -2.0 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 45% of the positive net
- Net -$87.63; at 1.5x slippage -$99.33; at 2x -$111.03
- Max drawdown $192.65 (17.9%, equity); liquidations 0; fees $35.99; funding paid +$0.00
- Skips: bias 6057, used 2874, regime 2496, room 2461, structure 1474, replayed 1440, score 535, event 493
- Against base: base took 105 it refused (mean -0.29R); it took 28 base did not (mean -0.08R)

### score80

- Expectancy: **-0.77R** per position (interval n/a (under 10 positions with an R, or one day)); -$8.11 per position
- Verdict: too early to tell (4 positions, 4 losses, win rate 0%)
- Viable: no (gross -116.8 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$32.43; at 1.5x slippage -$33.48; at 2x -$34.53
- Max drawdown $32.43 (3.2%, equity); liquidations 0; fees $2.99; funding paid +$0.00
- Skips: bias 6056, used 2871, regime 2496, room 2457, structure 1474, replayed 1440, score 635, event 493
- Against base: base took 118 it refused (mean -0.27R); it took 3 base did not (mean -0.69R)

### confirm

- Expectancy: **-0.21R** per position (95% interval -0.50R to +0.15R); -$2.63 per position
- Verdict: judged (103 positions, 64 losses, win rate 36%)
- Viable: no (gross -6.1 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 80% of the positive net (concentrated)
- Net -$270.88; at 1.5x slippage -$298.40; at 2x -$325.93
- Max drawdown $297.07 (25.8%, equity); liquidations 0; fees $85.57; funding paid +$0.00
- Skips: bias 6061, used 2891, regime 2497, room 2460, structure 1477, replayed 1440, event 494, symbol_open 251
- Against base: base took 44 it refused (mean -0.22R); it took 28 base did not (mean +0.06R)

### stop5m

- Expectancy: **-0.59R** per position (95% interval -0.74R to -0.43R); -$3.62 per position
- Verdict: judged (357 positions, 307 losses, win rate 13%)
- Viable: no (gross -18.8 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 100% of the positive net (concentrated)
- Net -$1,291.37; at 1.5x slippage -$1,444.37; at 2x -$1,597.37
- Max drawdown $1,076.77 (55.3%, equity); liquidations 0; fees $440.97; funding paid +$0.00
- Skips: bias 6094, used 3081, regime 2523, structure 1477, replayed 1440, room 1122, symbol_open 911, event 501
- Against base (same entries): 58 shared, mean difference -0.05R (99.7% interval -0.46R to +1.38R)

### retest

- Expectancy: **-0.32R** per position (95% interval -0.60R to +0.08R); -$4.02 per position
- Verdict: judged (102 positions, 74 losses, win rate 24%)
- Viable: no (gross -26.0 bps vs costs 13.0 bps per position)
- Concentration: PUMP carries 82% of the positive net (concentrated)
- Net -$409.99; at 1.5x slippage -$433.62; at 2x -$457.24
- Max drawdown $326.99 (27.7%, equity); liquidations 0; fees $71.25; funding paid +$0.00
- Skips: bias 6061, used 2888, regime 2497, room 2461, structure 1478, replayed 1440, event 493, symbol_open 360
- Against base (same entries): 82 shared, mean difference +0.06R (99.7% interval -0.02R to +0.21R)

### no_be

- Expectancy: **-0.32R** per position (95% interval -0.62R to +0.14R); -$3.95 per position
- Verdict: judged (115 positions, 86 losses, win rate 23%)
- Viable: no (gross -20.8 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 88% of the positive net (concentrated)
- Net -$453.88; at 1.5x slippage -$486.38; at 2x -$518.88
- Max drawdown $340.52 (25.7%, equity); liquidations 0; fees $99.58; funding paid +$0.00
- Skips: bias 6062, used 2900, regime 2498, room 2464, structure 1478, replayed 1440, event 494, symbol_open 391
- Against base (same entries): 112 shared, mean difference -0.02R (99.7% interval -0.14R to +0.18R)

### quick

- Expectancy: **-0.17R** per position (95% interval -0.49R to +0.25R); -$2.46 per position
- Verdict: judged (124 positions, 84 losses, win rate 31%)
- Viable: no (gross 0.1 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 77% of the positive net (concentrated)
- Net -$305.50; at 1.5x slippage -$339.30; at 2x -$373.10
- Max drawdown $322.01 (27.4%, equity); liquidations 0; fees $107.65; funding paid +$0.00
- Skips: bias 6059, used 2894, regime 2498, room 2463, structure 1478, replayed 1440, event 493, symbol_open 394
- Against base (same entries): 115 shared, mean difference +0.10R (99.7% interval +0.01R to +0.25R)

### ride

- Expectancy: **-0.28R** per position (95% interval -0.56R to +0.13R); -$3.38 per position
- Verdict: judged (119 positions, 82 losses, win rate 29%)
- Viable: no (gross -13.8 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 83% of the positive net (concentrated)
- Net -$402.30; at 1.5x slippage -$435.67; at 2x -$469.05
- Max drawdown $329.28 (22.0%, equity); liquidations 0; fees $102.09; funding paid +$0.00
- Skips: bias 6059, used 2898, regime 2498, room 2463, structure 1478, replayed 1440, event 493, symbol_open 393
- Against base (same entries): 119 shared, mean difference +0.00R (99.7% interval +0.00R to +0.00R)

### fixed10

- Expectancy: **-0.51R** per position (95% interval -0.71R to -0.25R); -$5.82 per position
- Verdict: too early to tell (90 positions, 67 losses, win rate 23%)
- Viable: no (gross -48.2 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 54% of the positive net
- Net -$523.79; at 1.5x slippage -$553.49; at 2x -$583.19
- Max drawdown $354.41 (21.2%, equity); liquidations 0; fees $90.05; funding paid +$0.00
- Skips: bias 6057, used 2885, regime 2497, room 2460, structure 1478, replayed 1440, event 492, symbol_open 262
- Against base: base took 42 it refused (mean +0.20R); it took 13 base did not (mean -0.37R)

### conviction

- Expectancy: **-0.17R** per position (95% interval -0.50R to +0.22R); -$1.24 per position
- Verdict: too early to tell (90 positions, 55 losses, win rate 37%)
- Viable: no (gross -0.2 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 84% of the positive net (concentrated)
- Net -$111.76; at 1.5x slippage -$130.06; at 2x -$148.36
- Max drawdown $256.12 (23.0%, equity); liquidations 0; fees $56.73; funding paid +$0.00
- Skips: bias 6060, used 2881, regime 2499, room 2462, structure 1474, replayed 1440, event 493, symbol_open 238
- Against base: base took 54 it refused (mean -0.39R); it took 25 base did not (mean -0.13R)

### scale

- Expectancy: **-0.20R** per position (95% interval -0.45R to +0.14R); -$2.67 per position
- Verdict: judged (119 positions, 75 losses, win rate 33%)
- Viable: no (gross -6.6 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 82% of the positive net (concentrated)
- Net -$317.34; at 1.5x slippage -$347.26; at 2x -$377.17
- Max drawdown $265.32 (23.9%, equity); liquidations 0; fees $97.63; funding paid +$0.00
- Skips: bias 6058, used 2886, regime 2497, room 2462, structure 1477, replayed 1440, event 492, symbol_open 393
- Against base (same entries): 119 shared, mean difference +0.07R (99.7% interval -0.04R to +0.18R)

### flat_events

- Expectancy: **-0.28R** per position (95% interval -0.56R to +0.13R); -$3.38 per position
- Verdict: judged (119 positions, 82 losses, win rate 29%)
- Viable: no (gross -13.8 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 83% of the positive net (concentrated)
- Net -$402.30; at 1.5x slippage -$435.67; at 2x -$469.05
- Max drawdown $329.28 (22.0%, equity); liquidations 0; fees $102.09; funding paid +$0.00
- Skips: bias 6059, used 2898, regime 2498, room 2463, structure 1478, replayed 1440, event 493, symbol_open 393
- Against base (same entries): 119 shared, mean difference +0.00R (99.7% interval +0.00R to +0.00R)

### night

- Expectancy: **-0.39R** per position (95% interval -0.85R to -0.00R); -$3.48 per position
- Verdict: too early to tell (29 positions, 21 losses, win rate 28%)
- Viable: no (gross -42.3 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 84% of the positive net (concentrated)
- Net -$100.89; at 1.5x slippage -$109.81; at 2x -$118.74
- Max drawdown $166.72 (15.6%, equity); liquidations 0; fees $25.53; funding paid +$0.00
- Skips: bias 6057, used 2879, regime 2496, room 2459, structure 1475, replayed 1440, hours 495, event 492
- Against base: base took 107 it refused (mean -0.29R); it took 17 base did not (mean -0.53R)

### swing

- Expectancy: **-0.27R** per position (95% interval -0.47R to +0.16R); -$4.97 per position
- Verdict: too early to tell (10 positions, 8 losses, win rate 11%)
- Viable: no (gross -135.4 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 98% of the positive net (concentrated)
- Net -$49.71; at 1.5x slippage -$50.27; at 2x -$50.82
- Max drawdown $81.97 (8.1%, equity); liquidations 0; fees $2.40; funding paid +$0.00
- Skips: kind 13277, used 2868, replayed 1440, event 492, cascade 134, symbol_open 4, max_open 2
- Against base: base took 119 it refused (mean -0.28R); it took 10 base did not (mean -0.27R)

### swing1h

- Expectancy: **-0.54R** per position (95% interval -1.01R to -0.02R); -$9.32 per position
- Verdict: too early to tell (13 positions, 11 losses, win rate 8%)
- Viable: no (gross -149.0 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 100% of the positive net (concentrated)
- Net -$121.15; at 1.5x slippage -$122.95; at 2x -$124.76
- Max drawdown $152.83 (14.8%, equity); liquidations 0; fees $6.11; funding paid +$0.00
- Skips: kind 13274, used 2868, replayed 1440, event 492, cascade 134, symbol_open 6
- Against base: base took 119 it refused (mean -0.28R); it took 13 base did not (mean -0.54R)

## How the losers ended

```
How the losers ended (positions closed at a loss)
base: 82 losers of 119 positions · stop hit 74 (avg -0.97R) · liquidated 0 (avg n/a) · other 8 (end_of_data 1, time 7)
  BTC: 8 · stop hit 8 · liquidated 0 · other 0
  DOGE: 5 · stop hit 4 · liquidated 0 · other 1
  ENA: 6 · stop hit 5 · liquidated 0 · other 1
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  FARTCOIN: 5 · stop hit 5 · liquidated 0 · other 0
  HYPE: 8 · stop hit 7 · liquidated 0 · other 1
  NEAR: 6 · stop hit 6 · liquidated 0 · other 0
  ONDO: 4 · stop hit 4 · liquidated 0 · other 0
  PUMP: 5 · stop hit 4 · liquidated 0 · other 1
  SOL: 4 · stop hit 4 · liquidated 0 · other 0
  TRUMP: 4 · stop hit 3 · liquidated 0 · other 1
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 7 · stop hit 6 · liquidated 0 · other 1
  XRP: 5 · stop hit 4 · liquidated 0 · other 1
  ZEC: 4 · stop hit 3 · liquidated 0 · other 1
  kPEPE: 6 · stop hit 6 · liquidated 0 · other 0
loose: 88 losers of 138 positions · stop hit 78 (avg -0.98R) · liquidated 0 (avg n/a) · other 10 (end_of_data 4, time 6)
  BTC: 9 · stop hit 9 · liquidated 0 · other 0
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 3 · stop hit 1 · liquidated 0 · other 2
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  FARTCOIN: 4 · stop hit 4 · liquidated 0 · other 0
  HYPE: 4 · stop hit 3 · liquidated 0 · other 1
  NEAR: 9 · stop hit 9 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 8 · stop hit 8 · liquidated 0 · other 0
  SOL: 10 · stop hit 10 · liquidated 0 · other 0
  TRUMP: 6 · stop hit 5 · liquidated 0 · other 1
  WIF: 3 · stop hit 3 · liquidated 0 · other 0
  WLD: 7 · stop hit 7 · liquidated 0 · other 0
  XRP: 6 · stop hit 4 · liquidated 0 · other 2
  ZEC: 7 · stop hit 5 · liquidated 0 · other 2
  kPEPE: 4 · stop hit 3 · liquidated 0 · other 1
score70: 23 losers of 42 positions · stop hit 22 (avg -0.92R) · liquidated 0 (avg n/a) · other 1 (end_of_data 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 2 · stop hit 2 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 2 · stop hit 2 · liquidated 0 · other 0
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 1 · liquidated 0 · other 1
  WLD: 3 · stop hit 3 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
score80: 4 losers of 4 positions · stop hit 4 (avg -0.77R) · liquidated 0 (avg n/a) · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 1 · stop hit 1 · liquidated 0 · other 0
confirm: 64 losers of 103 positions · stop hit 57 (avg -0.97R) · liquidated 0 (avg n/a) · other 7 (end_of_data 1, time 6)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  DOGE: 5 · stop hit 4 · liquidated 0 · other 1
  ENA: 5 · stop hit 4 · liquidated 0 · other 1
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  FARTCOIN: 4 · stop hit 4 · liquidated 0 · other 0
  HYPE: 6 · stop hit 5 · liquidated 0 · other 1
  NEAR: 4 · stop hit 4 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 4 · stop hit 3 · liquidated 0 · other 1
  SOL: 4 · stop hit 4 · liquidated 0 · other 0
  TRUMP: 3 · stop hit 2 · liquidated 0 · other 1
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 6 · stop hit 5 · liquidated 0 · other 1
  XRP: 2 · stop hit 1 · liquidated 0 · other 1
  ZEC: 4 · stop hit 4 · liquidated 0 · other 0
  kPEPE: 5 · stop hit 5 · liquidated 0 · other 0
stop5m: 307 losers of 357 positions · stop hit 306 (avg -1.00R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 21 · stop hit 21 · liquidated 0 · other 0
  DOGE: 12 · stop hit 12 · liquidated 0 · other 0
  ENA: 24 · stop hit 24 · liquidated 0 · other 0
  ETH: 18 · stop hit 18 · liquidated 0 · other 0
  FARTCOIN: 20 · stop hit 20 · liquidated 0 · other 0
  HYPE: 24 · stop hit 24 · liquidated 0 · other 0
  NEAR: 18 · stop hit 18 · liquidated 0 · other 0
  ONDO: 21 · stop hit 21 · liquidated 0 · other 0
  PUMP: 13 · stop hit 13 · liquidated 0 · other 0
  SOL: 21 · stop hit 21 · liquidated 0 · other 0
  TRUMP: 18 · stop hit 18 · liquidated 0 · other 0
  WIF: 16 · stop hit 16 · liquidated 0 · other 0
  WLD: 20 · stop hit 20 · liquidated 0 · other 0
  XRP: 18 · stop hit 17 · liquidated 0 · other 1
  ZEC: 18 · stop hit 18 · liquidated 0 · other 0
  kPEPE: 25 · stop hit 25 · liquidated 0 · other 0
retest: 74 losers of 102 positions · stop hit 69 (avg -0.97R) · liquidated 0 (avg n/a) · other 5 (end_of_data 1, time 4)
  BTC: 6 · stop hit 6 · liquidated 0 · other 0
  DOGE: 3 · stop hit 2 · liquidated 0 · other 1
  ENA: 7 · stop hit 7 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  FARTCOIN: 4 · stop hit 4 · liquidated 0 · other 0
  HYPE: 7 · stop hit 6 · liquidated 0 · other 1
  NEAR: 6 · stop hit 6 · liquidated 0 · other 0
  ONDO: 5 · stop hit 5 · liquidated 0 · other 0
  PUMP: 3 · stop hit 3 · liquidated 0 · other 0
  SOL: 5 · stop hit 5 · liquidated 0 · other 0
  TRUMP: 6 · stop hit 5 · liquidated 0 · other 1
  WLD: 6 · stop hit 5 · liquidated 0 · other 1
  XRP: 3 · stop hit 3 · liquidated 0 · other 0
  ZEC: 4 · stop hit 3 · liquidated 0 · other 1
  kPEPE: 6 · stop hit 6 · liquidated 0 · other 0
no_be: 86 losers of 115 positions · stop hit 78 (avg -0.94R) · liquidated 0 (avg n/a) · other 8 (end_of_data 1, time 7)
  BTC: 8 · stop hit 8 · liquidated 0 · other 0
  DOGE: 5 · stop hit 4 · liquidated 0 · other 1
  ENA: 7 · stop hit 6 · liquidated 0 · other 1
  ETH: 6 · stop hit 6 · liquidated 0 · other 0
  FARTCOIN: 4 · stop hit 4 · liquidated 0 · other 0
  HYPE: 8 · stop hit 7 · liquidated 0 · other 1
  NEAR: 6 · stop hit 6 · liquidated 0 · other 0
  ONDO: 4 · stop hit 4 · liquidated 0 · other 0
  PUMP: 5 · stop hit 4 · liquidated 0 · other 1
  SOL: 5 · stop hit 5 · liquidated 0 · other 0
  TRUMP: 4 · stop hit 3 · liquidated 0 · other 1
  WIF: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 6 · stop hit 5 · liquidated 0 · other 1
  XRP: 5 · stop hit 4 · liquidated 0 · other 1
  ZEC: 4 · stop hit 3 · liquidated 0 · other 1
  kPEPE: 7 · stop hit 7 · liquidated 0 · other 0
quick: 84 losers of 124 positions · stop hit 77 (avg -0.98R) · liquidated 0 (avg n/a) · other 7 (time 7)
  BTC: 8 · stop hit 8 · liquidated 0 · other 0
  DOGE: 5 · stop hit 4 · liquidated 0 · other 1
  ENA: 7 · stop hit 6 · liquidated 0 · other 1
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  FARTCOIN: 5 · stop hit 5 · liquidated 0 · other 0
  HYPE: 8 · stop hit 7 · liquidated 0 · other 1
  NEAR: 6 · stop hit 6 · liquidated 0 · other 0
  ONDO: 5 · stop hit 5 · liquidated 0 · other 0
  PUMP: 4 · stop hit 3 · liquidated 0 · other 1
  SOL: 6 · stop hit 6 · liquidated 0 · other 0
  TRUMP: 3 · stop hit 3 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 7 · stop hit 6 · liquidated 0 · other 1
  XRP: 5 · stop hit 4 · liquidated 0 · other 1
  ZEC: 4 · stop hit 3 · liquidated 0 · other 1
  kPEPE: 6 · stop hit 6 · liquidated 0 · other 0
ride: 82 losers of 119 positions · stop hit 74 (avg -0.97R) · liquidated 0 (avg n/a) · other 8 (end_of_data 1, time 7)
  BTC: 8 · stop hit 8 · liquidated 0 · other 0
  DOGE: 5 · stop hit 4 · liquidated 0 · other 1
  ENA: 6 · stop hit 5 · liquidated 0 · other 1
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  FARTCOIN: 5 · stop hit 5 · liquidated 0 · other 0
  HYPE: 8 · stop hit 7 · liquidated 0 · other 1
  NEAR: 6 · stop hit 6 · liquidated 0 · other 0
  ONDO: 4 · stop hit 4 · liquidated 0 · other 0
  PUMP: 5 · stop hit 4 · liquidated 0 · other 1
  SOL: 4 · stop hit 4 · liquidated 0 · other 0
  TRUMP: 4 · stop hit 3 · liquidated 0 · other 1
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 7 · stop hit 6 · liquidated 0 · other 1
  XRP: 5 · stop hit 4 · liquidated 0 · other 1
  ZEC: 4 · stop hit 3 · liquidated 0 · other 1
  kPEPE: 6 · stop hit 6 · liquidated 0 · other 0
fixed10: 67 losers of 90 positions · stop hit 62 (avg -1.01R) · liquidated 0 (avg n/a) · other 5 (time 5)
  BTC: 8 · stop hit 8 · liquidated 0 · other 0
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 6 · stop hit 5 · liquidated 0 · other 1
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  HYPE: 8 · stop hit 7 · liquidated 0 · other 1
  NEAR: 7 · stop hit 7 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 4 · stop hit 4 · liquidated 0 · other 0
  SOL: 6 · stop hit 6 · liquidated 0 · other 0
  TRUMP: 3 · stop hit 3 · liquidated 0 · other 0
  WLD: 3 · stop hit 3 · liquidated 0 · other 0
  XRP: 4 · stop hit 3 · liquidated 0 · other 1
  ZEC: 1 · stop hit 0 · liquidated 0 · other 1
  kPEPE: 6 · stop hit 6 · liquidated 0 · other 0
conviction: 55 losers of 90 positions · stop hit 51 (avg -0.94R) · liquidated 0 (avg n/a) · other 4 (end_of_data 1, time 3)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 4 · stop hit 4 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  FARTCOIN: 3 · stop hit 3 · liquidated 0 · other 0
  HYPE: 5 · stop hit 5 · liquidated 0 · other 0
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 3 · stop hit 3 · liquidated 0 · other 0
  SOL: 5 · stop hit 5 · liquidated 0 · other 0
  TRUMP: 3 · stop hit 2 · liquidated 0 · other 1
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 6 · stop hit 6 · liquidated 0 · other 0
  XRP: 3 · stop hit 2 · liquidated 0 · other 1
  ZEC: 3 · stop hit 2 · liquidated 0 · other 1
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
scale: 75 losers of 119 positions · stop hit 67 (avg -0.95R) · liquidated 0 (avg n/a) · other 8 (end_of_data 1, time 7)
  BTC: 7 · stop hit 7 · liquidated 0 · other 0
  DOGE: 5 · stop hit 4 · liquidated 0 · other 1
  ENA: 6 · stop hit 5 · liquidated 0 · other 1
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  FARTCOIN: 4 · stop hit 4 · liquidated 0 · other 0
  HYPE: 7 · stop hit 6 · liquidated 0 · other 1
  NEAR: 6 · stop hit 6 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 4 · stop hit 3 · liquidated 0 · other 1
  SOL: 4 · stop hit 4 · liquidated 0 · other 0
  TRUMP: 4 · stop hit 3 · liquidated 0 · other 1
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 5 · stop hit 4 · liquidated 0 · other 1
  XRP: 6 · stop hit 5 · liquidated 0 · other 1
  ZEC: 4 · stop hit 3 · liquidated 0 · other 1
  kPEPE: 5 · stop hit 5 · liquidated 0 · other 0
flat_events: 82 losers of 119 positions · stop hit 74 (avg -0.97R) · liquidated 0 (avg n/a) · other 8 (end_of_data 1, time 7)
  BTC: 8 · stop hit 8 · liquidated 0 · other 0
  DOGE: 5 · stop hit 4 · liquidated 0 · other 1
  ENA: 6 · stop hit 5 · liquidated 0 · other 1
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  FARTCOIN: 5 · stop hit 5 · liquidated 0 · other 0
  HYPE: 8 · stop hit 7 · liquidated 0 · other 1
  NEAR: 6 · stop hit 6 · liquidated 0 · other 0
  ONDO: 4 · stop hit 4 · liquidated 0 · other 0
  PUMP: 5 · stop hit 4 · liquidated 0 · other 1
  SOL: 4 · stop hit 4 · liquidated 0 · other 0
  TRUMP: 4 · stop hit 3 · liquidated 0 · other 1
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 7 · stop hit 6 · liquidated 0 · other 1
  XRP: 5 · stop hit 4 · liquidated 0 · other 1
  ZEC: 4 · stop hit 3 · liquidated 0 · other 1
  kPEPE: 6 · stop hit 6 · liquidated 0 · other 0
night: 21 losers of 29 positions · stop hit 21 (avg -0.96R) · liquidated 0 (avg n/a) · other 0
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 3 · stop hit 3 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 2 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 3 · stop hit 3 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
swing: 8 losers of 10 positions · stop hit 2 (avg -1.00R) · liquidated 0 (avg n/a) · other 6 (end_of_data 6)
  BTC: 1 · stop hit 0 · liquidated 0 · other 1
  DOGE: 1 · stop hit 0 · liquidated 0 · other 1
  ETH: 1 · stop hit 0 · liquidated 0 · other 1
  HYPE: 1 · stop hit 0 · liquidated 0 · other 1
  NEAR: 1 · stop hit 0 · liquidated 0 · other 1
  ONDO: 1 · stop hit 0 · liquidated 0 · other 1
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
swing1h: 11 losers of 13 positions · stop hit 8 (avg -1.01R) · liquidated 0 (avg n/a) · other 3 (end_of_data 3)
  BTC: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 1 · stop hit 1 · liquidated 0 · other 0
  ONDO: 1 · stop hit 0 · liquidated 0 · other 1
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 1 · stop hit 0 · liquidated 0 · other 1
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
```

## Filter attribution (shadow run)

| code | removed | removed losses | removed mean R | kept | kept mean R |
|---|---|---|---|---|---|
| event | 285 | 274 | -0.94R | 9187 | -0.60R |
| extension | 116 | 110 | -0.94R | 9356 | -0.60R |
| cascade | 116 | 109 | -0.92R | 9356 | -0.60R |
| regime | 4443 | 3450 | -0.61R | 5029 | -0.61R |
| daily | 1388 | 1031 | -0.58R | 8084 | -0.61R |
| bias | 4384 | 3220 | -0.54R | 5088 | -0.67R |
| structure | 4778 | 3492 | -0.54R | 4694 | -0.68R |
| chase | 67 | 58 | -0.77R | 9405 | -0.61R |
| leader | 74 | 55 | -0.43R | 9398 | -0.61R |

| book | refused | refused losses | refused mean R | kept | kept mean R |
|---|---|---|---|---|---|
| base | 9061 | 7015 | -0.61R | 411 | -0.60R |
| loose | 8752 | 6785 | -0.61R | 720 | -0.56R |
| score70 | 9393 | 7277 | -0.61R | 79 | -0.61R |
| score80 | 9468 | 7332 | -0.61R | 4 | -0.77R |
| confirm | 9195 | 7126 | -0.61R | 277 | -0.57R |
| stop5m | 8178 | 6297 | -0.60R | 1294 | -0.65R |
| retest | 9061 | 7015 | -0.61R | 411 | -0.60R |
| no_be | 9061 | 7015 | -0.61R | 411 | -0.60R |
| quick | 9061 | 7015 | -0.61R | 411 | -0.60R |
| ride | 9061 | 7015 | -0.61R | 411 | -0.60R |
| fixed10 | 9196 | 7104 | -0.60R | 276 | -0.73R |
| conviction | 9213 | 7150 | -0.61R | 259 | -0.50R |
| scale | 9061 | 7015 | -0.61R | 411 | -0.60R |
| flat_events | 9061 | 7015 | -0.61R | 411 | -0.60R |
| night | 9391 | 7275 | -0.61R | 81 | -0.60R |
| swing | 9472 | 7336 | -0.61R | 0 | n/a |
| swing1h | 9472 | 7336 | -0.61R | 0 | n/a |

