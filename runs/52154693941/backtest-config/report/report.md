# Perps backtest · paper only

Period: 2026-12-23 16:32 UTC to 2026-12-27 00:00 UTC (seam 2026-12-22 00:00 UTC) · venue binance · symbols BTC, ETH, SOL, DOGE, kPEPE, WIF, FARTCOIN, TRUMP, HYPE, ZEC, XRP, NEAR, PUMP, ENA, ONDO, WLD · decisions on 1m bars

events: fixed windows (entries only), event exits off: no calendar

Inputs the backtest lacks compared with live: news, order book, liquidations, polymarket.

- BTC: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes
- ETH: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes
- SOL: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes
- DOGE: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes
- kPEPE: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 15
- WIF: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 23
- FARTCOIN: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 34
- TRUMP: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 35
- HYPE: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 39
- ZEC: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes
- XRP: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes
- NEAR: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes
- PUMP: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 38
- ENA: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 26
- ONDO: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 23
- WLD: 7200 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 17
- Missing or damaged files (real gaps, entries blocked around them): 16
  - BTC funding: monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2026-12.zip
  - ETH funding: monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2026-12.zip
  - SOL funding: monthly/fundingRate/SOLUSDT/SOLUSDT-fundingRate-2026-12.zip
  - DOGE funding: monthly/fundingRate/DOGEUSDT/DOGEUSDT-fundingRate-2026-12.zip
  - kPEPE funding: monthly/fundingRate/1000PEPEUSDT/1000PEPEUSDT-fundingRate-2026-12.zip
  - WIF funding: monthly/fundingRate/WIFUSDT/WIFUSDT-fundingRate-2026-12.zip
  - FARTCOIN funding: monthly/fundingRate/FARTCOINUSDT/FARTCOINUSDT-fundingRate-2026-12.zip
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

- Expectancy: **-0.14R** per position (95% interval -0.82R to +0.94R); -$1.00 per position
- Verdict: too early to tell (25 positions, 17 losses, win rate 32%)
- Viable: no (gross -9.7 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 74% of the positive net (concentrated)
- Net -$25.04; at 1.5x slippage -$30.28; at 2x -$35.52
- Max drawdown $272.24 (21.8%, equity); liquidations 0; fees $15.42; funding paid +$0.00
- Skips: bias 5096, used 1648, room 1375, regime 1150, event 299, structure 298, symbol_open 67, score 59

### loose

- Expectancy: **-0.08R** per position (95% interval -0.50R to +0.69R); -$0.62 per position
- Verdict: too early to tell (39 positions, 23 losses, win rate 38%)
- Viable: no (gross 2.1 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 63% of the positive net (concentrated)
- Net -$24.10; at 1.5x slippage -$31.76; at 2x -$39.43
- Max drawdown $287.99 (22.8%, equity); liquidations 0; fees $24.94; funding paid +$0.00
- Skips: bias 5096, room 2636, used 1647, event 299, symbol_open 248, extension 67, cascade 51, max_open 32
- Against base: base took 12 it refused (mean -0.35R); it took 26 base did not (mean -0.15R)

### score70

- Expectancy: **-0.26R** per position (95% interval -0.71R to +0.02R); -$2.85 per position
- Verdict: too early to tell (14 positions, 8 losses, win rate 43%)
- Viable: no (gross -63.2 bps vs costs 16.9 bps per position)
- Concentration: XRP carries 50% of the positive net
- Net -$39.92; at 1.5x slippage -$43.20; at 2x -$46.49
- Max drawdown $189.01 (16.5%, equity); liquidations 0; fees $9.57; funding paid +$0.00
- Skips: bias 5095, used 1646, room 1375, regime 1150, event 299, structure 298, score 126, extension 55
- Against base: base took 18 it refused (mean -0.19R); it took 7 base did not (mean -0.52R)

### score80

- Expectancy: **-1.01R** per position (interval n/a (under 10 positions with an R, or one day)); -$12.19 per position
- Verdict: too early to tell (3 positions, 3 losses, win rate 0%)
- Viable: no (gross -186.5 bps vs costs 16.8 bps per position)
- Concentration: none
- Net -$36.56; at 1.5x slippage -$37.26; at 2x -$37.96
- Max drawdown $36.56 (3.7%, equity); liquidations 0; fees $1.98; funding paid +$0.00
- Skips: bias 5095, used 1646, room 1375, regime 1150, event 299, structure 298, score 153, extension 55
- Against base: base took 23 it refused (mean -0.06R); it took 1 base did not (mean -1.00R)

### confirm

- Expectancy: **-0.20R** per position (95% interval -0.82R to +0.93R); -$1.44 per position
- Verdict: too early to tell (24 positions, 17 losses, win rate 29%)
- Viable: no (gross -18.4 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 74% of the positive net (concentrated)
- Net -$34.56; at 1.5x slippage -$39.62; at 2x -$44.69
- Max drawdown $281.75 (22.6%, equity); liquidations 0; fees $14.91; funding paid +$0.00
- Skips: bias 5096, used 1648, room 1375, regime 1150, event 299, structure 298, score 59, extension 55
- Against base: base took 3 it refused (mean -0.27R); it took 2 base did not (mean -1.02R)

### stop5m

- Expectancy: **-0.66R** per position (95% interval -0.82R to -0.18R); -$3.99 per position
- Verdict: judged (147 positions, 128 losses, win rate 11%)
- Viable: no (gross -22.3 bps vs costs 17.0 bps per position)
- Concentration: PUMP carries 97% of the positive net (concentrated)
- Net -$586.33; at 1.5x slippage -$651.26; at 2x -$716.18
- Max drawdown $598.31 (29.7%, equity); liquidations 0; fees $185.47; funding paid +$0.00
- Skips: bias 5116, used 1766, regime 1157, room 546, score 519, event 302, structure 298, symbol_open 263
- Against base (same entries): 20 shared, mean difference -0.13R (99.7% interval -1.00R to +1.74R)

### retest

- Expectancy: **-0.23R** per position (95% interval -0.81R to +0.23R); -$2.06 per position
- Verdict: too early to tell (22 positions, 14 losses, win rate 36%)
- Viable: no (gross -44.2 bps vs costs 12.6 bps per position)
- Concentration: XRP carries 42% of the positive net
- Net -$45.35; at 1.5x slippage -$48.51; at 2x -$51.66
- Max drawdown $221.66 (18.8%, equity); liquidations 0; fees $9.09; funding paid +$0.00
- Skips: bias 5096, used 1647, room 1375, regime 1150, event 299, structure 298, symbol_open 66, score 59
- Against base (same entries): 18 shared, mean difference +0.05R (99.7% interval +0.00R to +0.10R)

### no_be

- Expectancy: **-0.20R** per position (95% interval -0.82R to +0.83R); -$1.49 per position
- Verdict: too early to tell (25 positions, 17 losses, win rate 32%)
- Viable: no (gross -21.7 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 77% of the positive net (concentrated)
- Net -$37.37; at 1.5x slippage -$42.61; at 2x -$47.85
- Max drawdown $284.57 (22.8%, equity); liquidations 0; fees $15.41; funding paid +$0.00
- Skips: bias 5096, used 1648, room 1375, regime 1150, event 299, structure 298, symbol_open 67, score 59
- Against base (same entries): 25 shared, mean difference -0.06R (99.7% interval -0.13R to +0.00R)

### quick

- Expectancy: **-0.13R** per position (95% interval -0.70R to +0.82R); -$0.84 per position
- Verdict: too early to tell (28 positions, 18 losses, win rate 33%)
- Viable: no (gross -14.4 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 75% of the positive net (concentrated)
- Net -$23.57; at 1.5x slippage -$28.90; at 2x -$34.23
- Max drawdown $267.62 (21.5%, equity); liquidations 0; fees $17.24; funding paid +$0.00
- Skips: bias 5096, used 1648, room 1375, regime 1150, event 299, structure 298, symbol_open 66, score 59
- Against base (same entries): 25 shared, mean difference +0.01R (99.7% interval -0.15R to +0.27R)

### ride

- Expectancy: **-0.14R** per position (95% interval -0.82R to +0.94R); -$1.00 per position
- Verdict: too early to tell (25 positions, 17 losses, win rate 32%)
- Viable: no (gross -9.7 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 74% of the positive net (concentrated)
- Net -$25.04; at 1.5x slippage -$30.28; at 2x -$35.52
- Max drawdown $272.24 (21.8%, equity); liquidations 0; fees $15.42; funding paid +$0.00
- Skips: bias 5096, used 1648, room 1375, regime 1150, event 299, structure 298, symbol_open 67, score 59
- Against base (same entries): 25 shared, mean difference +0.00R (99.7% interval +0.00R to +0.00R)

### fixed10

- Expectancy: **-0.12R** per position (interval n/a (under 10 positions with an R, or one day)); -$2.24 per position
- Verdict: too early to tell (9 positions, 5 losses, win rate 38%)
- Viable: no (gross -12.4 bps vs costs 16.9 bps per position)
- Concentration: XRP carries 100% of the positive net (concentrated)
- Net -$20.15; at 1.5x slippage -$23.15; at 2x -$26.15
- Max drawdown $175.60 (15.2%, equity); liquidations 0; fees $9.00; funding paid +$0.00
- Skips: bias 5095, used 1646, room 1375, regime 1150, event 299, structure 298, score 59, extension 55
- Against base: base took 18 it refused (mean -0.14R); it took 2 base did not (mean -0.08R)

### conviction

- Expectancy: **-0.10R** per position (95% interval -0.81R to +1.05R); -$1.39 per position
- Verdict: too early to tell (24 positions, 16 losses, win rate 33%)
- Viable: no (gross 4.6 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 69% of the positive net (concentrated)
- Net -$33.40; at 1.5x slippage -$37.62; at 2x -$41.85
- Max drawdown $198.80 (17.1%, equity); liquidations 0; fees $12.50; funding paid +$0.00
- Skips: bias 5096, used 1648, room 1375, regime 1150, event 299, structure 298, score 59, symbol_open 58
- Against base: base took 1 it refused (mean -1.05R); it took 0 base did not (mean n/a)

### scale

- Expectancy: **-0.11R** per position (95% interval -0.77R to +0.82R); -$0.55 per position
- Verdict: too early to tell (25 positions, 15 losses, win rate 38%)
- Viable: no (gross -7.9 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 53% of the positive net
- Net -$13.84; at 1.5x slippage -$18.27; at 2x -$22.70
- Max drawdown $187.80 (16.0%, equity); liquidations 0; fees $14.39; funding paid +$0.00
- Skips: bias 5096, used 1648, room 1375, regime 1150, event 299, structure 298, symbol_open 67, score 59
- Against base (same entries): 25 shared, mean difference +0.03R (99.7% interval -0.32R to +0.17R)

### flat_events

- Expectancy: **-0.14R** per position (95% interval -0.82R to +0.94R); -$1.00 per position
- Verdict: too early to tell (25 positions, 17 losses, win rate 32%)
- Viable: no (gross -9.7 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 74% of the positive net (concentrated)
- Net -$25.04; at 1.5x slippage -$30.28; at 2x -$35.52
- Max drawdown $272.24 (21.8%, equity); liquidations 0; fees $15.42; funding paid +$0.00
- Skips: bias 5096, used 1648, room 1375, regime 1150, event 299, structure 298, symbol_open 67, score 59
- Against base (same entries): 25 shared, mean difference +0.00R (99.7% interval +0.00R to +0.00R)

### night

- Expectancy: **+0.00R** per position (interval n/a (under 10 positions with an R, or one day)); -$0.45 per position
- Verdict: too early to tell (6 positions, 3 losses, win rate 50%)
- Viable: yes (gross 35.7 bps vs costs 16.8 bps per position)
- Concentration: PUMP carries 48% of the positive net
- Net -$2.68; at 1.5x slippage -$4.01; at 2x -$5.34
- Max drawdown $79.17 (7.4%, equity); liquidations 0; fees $3.80; funding paid +$0.00
- Skips: bias 5096, used 1648, room 1375, regime 1150, event 299, structure 298, hours 80, score 59
- Against base: base took 22 it refused (mean -0.02R); it took 3 base did not (mean +1.01R)

### swing

- Expectancy: **-0.24R** per position (interval n/a (under 10 positions with an R, or one day)); -$4.26 per position
- Verdict: too early to tell (6 positions, 5 losses, win rate 17%)
- Viable: no (gross -135.8 bps vs costs 16.2 bps per position)
- Concentration: PUMP carries 100% of the positive net (concentrated)
- Net -$25.58; at 1.5x slippage -$25.87; at 2x -$26.16
- Max drawdown $47.62 (4.7%, equity); liquidations 0; fees $1.44; funding paid +$0.00
- Skips: kind 8151, used 1646, event 299, cascade 51, symbol_open 2
- Against base: base took 25 it refused (mean -0.14R); it took 6 base did not (mean -0.24R)

### swing1h

- Expectancy: **-0.52R** per position (interval n/a (under 10 positions with an R, or one day)); -$9.20 per position
- Verdict: too early to tell (7 positions, 6 losses, win rate 14%)
- Viable: no (gross -162.5 bps vs costs 16.6 bps per position)
- Concentration: PUMP carries 100% of the positive net (concentrated)
- Net -$64.39; at 1.5x slippage -$65.34; at 2x -$66.28
- Max drawdown $109.48 (10.6%, equity); liquidations 0; fees $3.27; funding paid +$0.00
- Skips: kind 8149, used 1646, event 299, cascade 51, symbol_open 3
- Against base: base took 25 it refused (mean -0.14R); it took 7 base did not (mean -0.52R)

## How the losers ended

```
How the losers ended (positions closed at a loss)
base: 17 losers of 25 positions · stop hit 16 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
loose: 23 losers of 39 positions · stop hit 19 (avg -1.01R) · liquidated 0 (avg n/a) · other 4 (end_of_data 3, time 1)
  BTC: 2 · stop hit 1 · liquidated 0 · other 1
  DOGE: 1 · stop hit 0 · liquidated 0 · other 1
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  HYPE: 2 · stop hit 2 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 2 · stop hit 1 · liquidated 0 · other 1
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 1 · stop hit 0 · liquidated 0 · other 1
score70: 8 losers of 14 positions · stop hit 8 (avg -1.01R) · liquidated 0 (avg n/a) · other 0
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 2 · stop hit 2 · liquidated 0 · other 0
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
score80: 3 losers of 3 positions · stop hit 3 (avg -1.01R) · liquidated 0 (avg n/a) · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
confirm: 17 losers of 24 positions · stop hit 16 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
stop5m: 128 losers of 147 positions · stop hit 128 (avg -1.01R) · liquidated 0 (avg n/a) · other 0
  BTC: 9 · stop hit 9 · liquidated 0 · other 0
  DOGE: 9 · stop hit 9 · liquidated 0 · other 0
  ENA: 17 · stop hit 17 · liquidated 0 · other 0
  ETH: 11 · stop hit 11 · liquidated 0 · other 0
  FARTCOIN: 8 · stop hit 8 · liquidated 0 · other 0
  HYPE: 6 · stop hit 6 · liquidated 0 · other 0
  NEAR: 5 · stop hit 5 · liquidated 0 · other 0
  ONDO: 7 · stop hit 7 · liquidated 0 · other 0
  PUMP: 4 · stop hit 4 · liquidated 0 · other 0
  SOL: 4 · stop hit 4 · liquidated 0 · other 0
  TRUMP: 8 · stop hit 8 · liquidated 0 · other 0
  WIF: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 14 · stop hit 14 · liquidated 0 · other 0
  XRP: 7 · stop hit 7 · liquidated 0 · other 0
  ZEC: 9 · stop hit 9 · liquidated 0 · other 0
  kPEPE: 8 · stop hit 8 · liquidated 0 · other 0
retest: 14 losers of 22 positions · stop hit 14 (avg -1.01R) · liquidated 0 (avg n/a) · other 0
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 1 · stop hit 1 · liquidated 0 · other 0
no_be: 17 losers of 25 positions · stop hit 16 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
quick: 18 losers of 28 positions · stop hit 14 (avg -1.01R) · liquidated 0 (avg n/a) · other 4 (time 4)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 0 · liquidated 0 · other 1
  ENA: 2 · stop hit 2 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 2 · stop hit 1 · liquidated 0 · other 1
  PUMP: 2 · stop hit 1 · liquidated 0 · other 1
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
ride: 17 losers of 25 positions · stop hit 16 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
fixed10: 5 losers of 9 positions · stop hit 4 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (end_of_data 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  XRP: 1 · stop hit 0 · liquidated 0 · other 1
conviction: 16 losers of 24 positions · stop hit 15 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
scale: 15 losers of 25 positions · stop hit 14 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  ENA: 2 · stop hit 2 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
flat_events: 17 losers of 25 positions · stop hit 16 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  ZEC: 1 · stop hit 1 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 1 · liquidated 0 · other 1
night: 3 losers of 6 positions · stop hit 3 (avg -1.01R) · liquidated 0 (avg n/a) · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 1 · stop hit 1 · liquidated 0 · other 0
swing: 5 losers of 6 positions · stop hit 0 (avg n/a) · liquidated 0 (avg n/a) · other 5 (end_of_data 5)
  BTC: 1 · stop hit 0 · liquidated 0 · other 1
  ETH: 1 · stop hit 0 · liquidated 0 · other 1
  HYPE: 1 · stop hit 0 · liquidated 0 · other 1
  TRUMP: 1 · stop hit 0 · liquidated 0 · other 1
  XRP: 1 · stop hit 0 · liquidated 0 · other 1
swing1h: 6 losers of 7 positions · stop hit 4 (avg -1.01R) · liquidated 0 (avg n/a) · other 2 (end_of_data 2)
  BTC: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 1 · stop hit 0 · liquidated 0 · other 1
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  XRP: 1 · stop hit 0 · liquidated 0 · other 1
```

## Filter attribution (shadow run)

| code | removed | removed losses | removed mean R | kept | kept mean R |
|---|---|---|---|---|---|
| structure | 1029 | 1016 | -0.98R | 1558 | -0.89R |
| event | 121 | 118 | -0.96R | 2466 | -0.92R |
| bias | 1429 | 1394 | -0.95R | 1158 | -0.88R |
| regime | 1239 | 1184 | -0.92R | 1348 | -0.93R |
| daily | 418 | 372 | -0.81R | 2169 | -0.94R |
| cascade | 29 | 29 | -1.01R | 2558 | -0.92R |
| chase | 10 | 9 | -0.83R | 2577 | -0.92R |
| extension | 67 | 65 | -0.96R | 2520 | -0.92R |
| leader | 19 | 19 | -0.95R | 2568 | -0.92R |

| book | refused | refused losses | refused mean R | kept | kept mean R |
|---|---|---|---|---|---|
| base | 2548 | 2439 | -0.92R | 39 | -0.90R |
| loose | 2453 | 2346 | -0.92R | 134 | -0.92R |
| score70 | 2576 | 2464 | -0.92R | 11 | -1.05R |
| score80 | 2585 | 2473 | -0.92R | 2 | -1.01R |
| confirm | 2554 | 2444 | -0.92R | 33 | -0.95R |
| stop5m | 2381 | 2284 | -0.93R | 206 | -0.86R |
| retest | 2548 | 2439 | -0.92R | 39 | -0.90R |
| no_be | 2548 | 2439 | -0.92R | 39 | -0.90R |
| quick | 2548 | 2439 | -0.92R | 39 | -0.90R |
| ride | 2548 | 2439 | -0.92R | 39 | -0.90R |
| fixed10 | 2578 | 2468 | -0.92R | 9 | -0.79R |
| conviction | 2550 | 2441 | -0.92R | 37 | -0.90R |
| scale | 2548 | 2439 | -0.92R | 39 | -0.90R |
| flat_events | 2548 | 2439 | -0.92R | 39 | -0.90R |
| night | 2577 | 2465 | -0.92R | 10 | -1.05R |
| swing | 2587 | 2475 | -0.92R | 0 | n/a |
| swing1h | 2587 | 2475 | -0.92R | 0 | n/a |

