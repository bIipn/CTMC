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

- Expectancy: **-0.24R** per position (95% interval -0.66R to +0.40R); -$2.16 per position
- Verdict: too early to tell (45 positions, 31 losses, win rate 30%)
- Viable: no (gross -7.2 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 86% of the positive net (concentrated)
- Net -$97.02; at 1.5x slippage -$107.02; at 2x -$117.01
- Max drawdown $370.09 (29.7%, equity); liquidations 0; fees $29.24; funding paid +$0.00
- Skips: bias 8327, used 2880, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134

### loose

- Expectancy: **-0.19R** per position (95% interval -0.58R to +0.36R); -$1.79 per position
- Verdict: too early to tell (60 positions, 38 losses, win rate 33%)
- Viable: no (gross -9.3 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 93% of the positive net (concentrated)
- Net -$107.13; at 1.5x slippage -$120.03; at 2x -$132.92
- Max drawdown $397.36 (31.5%, equity); liquidations 0; fees $39.25; funding paid +$0.00
- Skips: bias 8329, room 4288, used 2880, replayed 1440, event 492, symbol_open 367, cascade 135, extension 106
- Against base: base took 22 it refused (mean -0.23R); it took 37 base did not (mean -0.15R)

### score70

- Expectancy: **-0.25R** per position (95% interval -0.74R to +0.01R); -$2.45 per position
- Verdict: too early to tell (22 positions, 13 losses, win rate 38%)
- Viable: no (gross -42.3 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 58% of the positive net
- Net -$53.94; at 1.5x slippage -$58.72; at 2x -$63.51
- Max drawdown $222.70 (19.5%, equity); liquidations 0; fees $14.11; funding paid +$0.00
- Skips: bias 8323, used 2868, room 2330, regime 1849, replayed 1440, event 492, structure 367, score 217
- Against base: base took 34 it refused (mean -0.34R); it took 11 base did not (mean -0.55R)

### score80

- Expectancy: **-1.01R** per position (interval n/a (under 10 positions with an R, or one day)); -$12.67 per position
- Verdict: too early to tell (4 positions, 4 losses, win rate 0%)
- Viable: no (gross -208.0 bps vs costs 16.9 bps per position)
- Concentration: none
- Net -$50.70; at 1.5x slippage -$51.57; at 2x -$52.45
- Max drawdown $50.70 (5.1%, equity); liquidations 0; fees $2.49; funding paid +$0.00
- Skips: bias 8323, used 2868, room 2330, regime 1849, replayed 1440, event 492, structure 367, score 266
- Against base: base took 42 it refused (mean -0.18R); it took 1 base did not (mean -1.00R)

### confirm

- Expectancy: **-0.22R** per position (95% interval -0.67R to +0.47R); -$1.79 per position
- Verdict: too early to tell (41 positions, 28 losses, win rate 30%)
- Viable: no (gross -4.1 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 82% of the positive net (concentrated)
- Net -$73.23; at 1.5x slippage -$82.18; at 2x -$91.12
- Max drawdown $356.33 (28.6%, equity); liquidations 0; fees $26.25; funding paid +$0.00
- Skips: bias 8327, used 2880, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134
- Against base: base took 8 it refused (mean -0.19R); it took 4 base did not (mean +0.01R)

### stop5m

- Expectancy: **-0.49R** per position (95% interval -0.74R to -0.14R); -$2.90 per position
- Verdict: judged (236 positions, 201 losses, win rate 13%)
- Viable: no (gross -12.6 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 99% of the positive net (concentrated)
- Net -$684.72; at 1.5x slippage -$786.52; at 2x -$888.32
- Max drawdown $834.03 (41.5%, equity); liquidations 0; fees $294.50; funding paid +$0.00
- Skips: bias 8364, used 3061, regime 1861, replayed 1440, room 1007, score 860, event 496, symbol_open 433
- Against base (same entries): 31 shared, mean difference +0.58R (99.7% interval -0.75R to +4.68R)

### retest

- Expectancy: **-0.31R** per position (95% interval -0.78R to +0.20R); -$2.59 per position
- Verdict: too early to tell (39 positions, 26 losses, win rate 33%)
- Viable: no (gross -30.8 bps vs costs 12.6 bps per position)
- Concentration: PUMP carries 66% of the positive net (concentrated)
- Net -$100.96; at 1.5x slippage -$107.12; at 2x -$113.27
- Max drawdown $322.96 (27.5%, equity); liquidations 0; fees $18.17; funding paid +$0.00
- Skips: bias 8328, used 2873, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134
- Against base (same entries): 33 shared, mean difference -0.01R (99.7% interval -0.14R to +0.08R)

### no_be

- Expectancy: **-0.31R** per position (95% interval -0.71R to +0.32R); -$2.76 per position
- Verdict: too early to tell (44 positions, 30 losses, win rate 30%)
- Viable: no (gross -25.9 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 83% of the positive net (concentrated)
- Net -$121.59; at 1.5x slippage -$131.23; at 2x -$140.88
- Max drawdown $382.21 (30.6%, equity); liquidations 0; fees $28.25; funding paid +$0.00
- Skips: bias 8327, used 2880, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134
- Against base (same entries): 44 shared, mean difference -0.09R (99.7% interval -0.16R to +0.00R)

### quick

- Expectancy: **-0.09R** per position (95% interval -0.53R to +0.46R); -$0.39 per position
- Verdict: too early to tell (48 positions, 29 losses, win rate 37%)
- Viable: no (gross 11.2 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 78% of the positive net (concentrated)
- Net -$18.48; at 1.5x slippage -$27.97; at 2x -$37.45
- Max drawdown $337.57 (27.1%, equity); liquidations 0; fees $31.05; funding paid +$0.00
- Skips: bias 8327, used 2880, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134
- Against base (same entries): 44 shared, mean difference +0.10R (99.7% interval -0.09R to +0.25R)

### ride

- Expectancy: **-0.24R** per position (95% interval -0.66R to +0.40R); -$2.16 per position
- Verdict: too early to tell (45 positions, 31 losses, win rate 30%)
- Viable: no (gross -7.2 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 86% of the positive net (concentrated)
- Net -$97.02; at 1.5x slippage -$107.02; at 2x -$117.01
- Max drawdown $370.09 (29.7%, equity); liquidations 0; fees $29.24; funding paid +$0.00
- Skips: bias 8327, used 2880, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134
- Against base (same entries): 45 shared, mean difference +0.00R (99.7% interval +0.00R to +0.00R)

### fixed10

- Expectancy: **-0.48R** per position (95% interval -0.96R to +0.27R); -$5.66 per position
- Verdict: too early to tell (18 positions, 12 losses, win rate 25%)
- Viable: no (gross -46.6 bps vs costs 17.0 bps per position)
- Concentration: XRP carries 100% of the positive net (concentrated)
- Net -$101.89; at 1.5x slippage -$108.04; at 2x -$114.19
- Max drawdown $257.34 (22.3%, equity); liquidations 0; fees $17.99; funding paid +$0.00
- Skips: bias 8326, used 2878, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134
- Against base: base took 30 it refused (mean -0.04R); it took 3 base did not (mean +0.29R)

### conviction

- Expectancy: **-0.22R** per position (95% interval -0.66R to +0.43R); -$1.51 per position
- Verdict: too early to tell (44 positions, 30 losses, win rate 30%)
- Viable: no (gross 0.6 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 84% of the positive net (concentrated)
- Net -$66.27; at 1.5x slippage -$73.78; at 2x -$81.28
- Max drawdown $267.47 (23.0%, equity); liquidations 0; fees $22.02; funding paid +$0.00
- Skips: bias 8327, used 2880, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134
- Against base: base took 1 it refused (mean -1.05R); it took 0 base did not (mean n/a)

### scale

- Expectancy: **-0.18R** per position (95% interval -0.56R to +0.35R); -$1.49 per position
- Verdict: too early to tell (45 positions, 28 losses, win rate 33%)
- Viable: no (gross -5.2 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 72% of the positive net (concentrated)
- Net -$66.98; at 1.5x slippage -$75.56; at 2x -$84.14
- Max drawdown $269.34 (22.9%, equity); liquidations 0; fees $27.48; funding paid +$0.00
- Skips: bias 8327, used 2880, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134
- Against base (same entries): 45 shared, mean difference +0.06R (99.7% interval -0.13R to +0.17R)

### flat_events

- Expectancy: **-0.24R** per position (95% interval -0.66R to +0.40R); -$2.16 per position
- Verdict: too early to tell (45 positions, 31 losses, win rate 30%)
- Viable: no (gross -7.2 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 86% of the positive net (concentrated)
- Net -$97.02; at 1.5x slippage -$107.02; at 2x -$117.01
- Max drawdown $370.09 (29.7%, equity); liquidations 0; fees $29.24; funding paid +$0.00
- Skips: bias 8327, used 2880, room 2330, regime 1849, replayed 1440, event 492, structure 367, cascade 134
- Against base (same entries): 45 shared, mean difference +0.00R (99.7% interval +0.00R to +0.00R)

### night

- Expectancy: **-0.44R** per position (95% interval -1.12R to +0.13R); -$5.17 per position
- Verdict: too early to tell (10 positions, 7 losses, win rate 30%)
- Viable: no (gross -38.3 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 67% of the positive net (concentrated)
- Net -$51.73; at 1.5x slippage -$54.28; at 2x -$56.84
- Max drawdown $128.23 (11.9%, equity); liquidations 0; fees $7.29; funding paid +$0.00
- Skips: bias 8326, used 2879, room 2330, regime 1849, replayed 1440, event 492, structure 367, hours 145
- Against base: base took 39 it refused (mean -0.11R); it took 4 base did not (mean +0.51R)

### swing

- Expectancy: **-0.27R** per position (95% interval -0.47R to +0.16R); -$4.97 per position
- Verdict: too early to tell (10 positions, 8 losses, win rate 11%)
- Viable: no (gross -135.4 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 98% of the positive net (concentrated)
- Net -$49.71; at 1.5x slippage -$50.27; at 2x -$50.82
- Max drawdown $81.97 (8.1%, equity); liquidations 0; fees $2.40; funding paid +$0.00
- Skips: kind 13277, used 2868, replayed 1440, event 492, cascade 134, symbol_open 4, max_open 2
- Against base: base took 45 it refused (mean -0.24R); it took 10 base did not (mean -0.27R)

### swing1h

- Expectancy: **-0.54R** per position (95% interval -1.01R to -0.02R); -$9.32 per position
- Verdict: too early to tell (13 positions, 11 losses, win rate 8%)
- Viable: no (gross -149.0 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 100% of the positive net (concentrated)
- Net -$121.15; at 1.5x slippage -$122.95; at 2x -$124.76
- Max drawdown $152.83 (14.8%, equity); liquidations 0; fees $6.11; funding paid +$0.00
- Skips: kind 13274, used 2868, replayed 1440, event 492, cascade 134, symbol_open 6
- Against base: base took 45 it refused (mean -0.24R); it took 13 base did not (mean -0.54R)

## How the losers ended

```
How the losers ended (positions closed at a loss)
base: 31 losers of 45 positions · stop hit 30 (avg -1.03R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  FARTCOIN: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
loose: 38 losers of 60 positions · stop hit 37 (avg -0.98R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 3 · stop hit 3 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  FARTCOIN: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 5 · stop hit 5 · liquidated 0 · other 0
  ONDO: 2 · stop hit 2 · liquidated 0 · other 0
  PUMP: 2 · stop hit 2 · liquidated 0 · other 0
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 2 · liquidated 0 · other 0
  WIF: 3 · stop hit 3 · liquidated 0 · other 0
  WLD: 1 · stop hit 1 · liquidated 0 · other 0
  XRP: 2 · stop hit 2 · liquidated 0 · other 0
  ZEC: 2 · stop hit 2 · liquidated 0 · other 0
  kPEPE: 3 · stop hit 2 · liquidated 0 · other 1
score70: 13 losers of 22 positions · stop hit 13 (avg -1.02R) · liquidated 0 (avg n/a) · other 0
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 2 · stop hit 2 · liquidated 0 · other 0
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 2 · stop hit 2 · liquidated 0 · other 0
  NEAR: 1 · stop hit 1 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 1 · stop hit 1 · liquidated 0 · other 0
score80: 4 losers of 4 positions · stop hit 4 (avg -1.01R) · liquidated 0 (avg n/a) · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 1 · stop hit 1 · liquidated 0 · other 0
confirm: 28 losers of 41 positions · stop hit 27 (avg -1.02R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 3 · stop hit 3 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  FARTCOIN: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
stop5m: 201 losers of 236 positions · stop hit 200 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (end_of_data 1)
  BTC: 13 · stop hit 12 · liquidated 0 · other 1
  DOGE: 13 · stop hit 13 · liquidated 0 · other 0
  ENA: 19 · stop hit 19 · liquidated 0 · other 0
  ETH: 17 · stop hit 17 · liquidated 0 · other 0
  FARTCOIN: 13 · stop hit 13 · liquidated 0 · other 0
  HYPE: 9 · stop hit 9 · liquidated 0 · other 0
  NEAR: 9 · stop hit 9 · liquidated 0 · other 0
  ONDO: 14 · stop hit 14 · liquidated 0 · other 0
  PUMP: 5 · stop hit 5 · liquidated 0 · other 0
  SOL: 12 · stop hit 12 · liquidated 0 · other 0
  TRUMP: 13 · stop hit 13 · liquidated 0 · other 0
  WIF: 9 · stop hit 9 · liquidated 0 · other 0
  WLD: 23 · stop hit 23 · liquidated 0 · other 0
  XRP: 9 · stop hit 9 · liquidated 0 · other 0
  ZEC: 12 · stop hit 12 · liquidated 0 · other 0
  kPEPE: 11 · stop hit 11 · liquidated 0 · other 0
retest: 26 losers of 39 positions · stop hit 25 (avg -1.03R) · liquidated 0 (avg n/a) · other 1 (end_of_data 1)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  ENA: 4 · stop hit 3 · liquidated 0 · other 1
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  FARTCOIN: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 1 · stop hit 1 · liquidated 0 · other 0
no_be: 30 losers of 44 positions · stop hit 29 (avg -1.02R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  FARTCOIN: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
quick: 29 losers of 48 positions · stop hit 25 (avg -1.02R) · liquidated 0 (avg n/a) · other 4 (time 4)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  DOGE: 1 · stop hit 0 · liquidated 0 · other 1
  ENA: 2 · stop hit 2 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  FARTCOIN: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 2 · stop hit 2 · liquidated 0 · other 0
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 2 · stop hit 1 · liquidated 0 · other 1
  PUMP: 2 · stop hit 1 · liquidated 0 · other 1
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
ride: 31 losers of 45 positions · stop hit 30 (avg -1.03R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  FARTCOIN: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
fixed10: 12 losers of 18 positions · stop hit 12 (avg -1.05R) · liquidated 0 (avg n/a) · other 0
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
conviction: 30 losers of 44 positions · stop hit 29 (avg -1.03R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  FARTCOIN: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
scale: 28 losers of 45 positions · stop hit 27 (avg -0.96R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  ENA: 2 · stop hit 2 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  FARTCOIN: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
flat_events: 31 losers of 45 positions · stop hit 30 (avg -1.03R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 4 · stop hit 4 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  FARTCOIN: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 3 · stop hit 3 · liquidated 0 · other 0
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
night: 7 losers of 10 positions · stop hit 7 (avg -1.06R) · liquidated 0 (avg n/a) · other 0
  BTC: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 1 · stop hit 1 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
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
| event | 202 | 199 | -0.97R | 4590 | -0.91R |
| regime | 2275 | 2163 | -0.92R | 2517 | -0.91R |
| structure | 2131 | 2008 | -0.92R | 2661 | -0.91R |
| bias | 2879 | 2717 | -0.92R | 1913 | -0.91R |
| daily | 702 | 645 | -0.87R | 4090 | -0.92R |
| cascade | 81 | 81 | -1.02R | 4711 | -0.91R |
| chase | 55 | 52 | -0.92R | 4737 | -0.91R |
| extension | 86 | 84 | -0.97R | 4706 | -0.91R |
| leader | 38 | 34 | -0.82R | 4754 | -0.92R |

| book | refused | refused losses | refused mean R | kept | kept mean R |
|---|---|---|---|---|---|
| base | 4732 | 4477 | -0.92R | 60 | -0.64R |
| loose | 4613 | 4362 | -0.92R | 179 | -0.82R |
| score70 | 4778 | 4512 | -0.91R | 14 | -1.04R |
| score80 | 4789 | 4523 | -0.91R | 3 | -1.01R |
| confirm | 4743 | 4485 | -0.92R | 49 | -0.69R |
| stop5m | 4469 | 4226 | -0.92R | 323 | -0.87R |
| retest | 4732 | 4477 | -0.92R | 60 | -0.64R |
| no_be | 4732 | 4477 | -0.92R | 60 | -0.64R |
| quick | 4732 | 4477 | -0.92R | 60 | -0.64R |
| ride | 4732 | 4477 | -0.92R | 60 | -0.64R |
| fixed10 | 4776 | 4512 | -0.91R | 16 | -0.94R |
| conviction | 4734 | 4479 | -0.92R | 58 | -0.63R |
| scale | 4732 | 4477 | -0.92R | 60 | -0.64R |
| flat_events | 4732 | 4477 | -0.92R | 60 | -0.64R |
| night | 4776 | 4510 | -0.91R | 16 | -1.09R |
| swing | 4792 | 4526 | -0.91R | 0 | n/a |
| swing1h | 4792 | 4526 | -0.91R | 0 | n/a |

