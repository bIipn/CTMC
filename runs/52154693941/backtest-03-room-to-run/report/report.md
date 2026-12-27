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

- Expectancy: **-0.32R** per position (95% interval -0.60R to +0.12R); -$4.22 per position
- Verdict: too early to tell (78 positions, 54 losses, win rate 29%)
- Viable: no (gross -26.8 bps vs costs 16.9 bps per position)
- Concentration: WIF carries 71% of the positive net (concentrated)
- Net -$329.16; at 1.5x slippage -$350.26; at 2x -$371.36
- Max drawdown $248.21 (22.0%, equity); liquidations 0; fees $66.53; funding paid +$0.00
- Skips: bias 3704, used 1661, regime 1553, room 1445, structure 975, event 299, symbol_open 261, extension 55

### loose

- Expectancy: **-0.11R** per position (95% interval -0.44R to +0.45R); -$1.77 per position
- Verdict: too early to tell (84 positions, 49 losses, win rate 41%)
- Viable: no (gross 0.3 bps vs costs 17.0 bps per position)
- Concentration: FARTCOIN carries 28% of the positive net
- Net -$148.56; at 1.5x slippage -$171.06; at 2x -$193.56
- Max drawdown $401.11 (32.0%, equity); liquidations 0; fees $73.61; funding paid +$0.00
- Skips: bias 3703, room 3163, used 1648, symbol_open 469, score 454, event 299, max_open 180, extension 67
- Against base: base took 54 it refused (mean -0.41R); it took 60 base did not (mean -0.11R)

### score70

- Expectancy: **-0.14R** per position (95% interval -0.49R to +0.07R); -$2.72 per position
- Verdict: too early to tell (28 positions, 14 losses, win rate 48%)
- Viable: no (gross -13.4 bps vs costs 16.9 bps per position)
- Concentration: WIF carries 65% of the positive net (concentrated)
- Net -$76.14; at 1.5x slippage -$84.07; at 2x -$91.99
- Max drawdown $151.04 (14.1%, equity); liquidations 0; fees $24.98; funding paid +$0.00
- Skips: bias 3703, used 1650, regime 1551, room 1443, structure 972, score 329, event 300, extension 55
- Against base: base took 67 it refused (mean -0.33R); it took 17 base did not (mean -0.07R)

### score80

- Expectancy: **-0.69R** per position (interval n/a (under 10 positions with an R, or one day)); -$7.57 per position
- Verdict: too early to tell (3 positions, 3 losses, win rate 0%)
- Viable: no (gross -94.4 bps vs costs 16.9 bps per position)
- Concentration: none
- Net -$22.72; at 1.5x slippage -$23.60; at 2x -$24.47
- Max drawdown $29.29 (2.9%, equity); liquidations 0; fees $2.49; funding paid +$0.00
- Skips: bias 3703, used 1649, regime 1551, room 1442, structure 972, score 394, event 300, extension 55
- Against base: base took 77 it refused (mean -0.31R); it took 2 base did not (mean -0.53R)

### confirm

- Expectancy: **-0.26R** per position (95% interval -0.48R to +0.09R); -$3.40 per position
- Verdict: too early to tell (71 positions, 46 losses, win rate 34%)
- Viable: no (gross -18.9 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 74% of the positive net (concentrated)
- Net -$241.26; at 1.5x slippage -$259.88; at 2x -$278.51
- Max drawdown $297.07 (25.8%, equity); liquidations 0; fees $59.03; funding paid +$0.00
- Skips: bias 3706, used 1654, regime 1552, room 1443, structure 974, event 300, symbol_open 148, confirm 130
- Against base: base took 26 it refused (mean -0.40R); it took 19 base did not (mean -0.20R)

### stop5m

- Expectancy: **-0.70R** per position (95% interval -0.79R to -0.58R); -$4.25 per position
- Verdict: judged (232 positions, 204 losses, win rate 11%)
- Viable: no (gross -25.7 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$986.31; at 1.5x slippage -$1,085.64; at 2x -$1,184.96
- Max drawdown $934.16 (48.0%, equity); liquidations 0; fees $286.89; funding paid +$0.00
- Skips: bias 3724, used 1794, regime 1573, structure 973, room 609, symbol_open 564, event 304, streak 222
- Against base (same entries): 44 shared, mean difference -0.21R (99.7% interval -0.26R to -0.14R)

### retest

- Expectancy: **-0.38R** per position (95% interval -0.73R to +0.09R); -$4.59 per position
- Verdict: too early to tell (72 positions, 53 losses, win rate 24%)
- Viable: no (gross -39.8 bps vs costs 12.9 bps per position)
- Concentration: WIF carries 100% of the positive net (concentrated)
- Net -$330.36; at 1.5x slippage -$346.03; at 2x -$361.71
- Max drawdown $326.99 (27.7%, equity); liquidations 0; fees $49.86; funding paid +$0.00
- Skips: bias 3705, used 1656, regime 1552, room 1445, structure 975, event 299, symbol_open 249, extension 55
- Against base (same entries): 57 shared, mean difference +0.10R (99.7% interval +0.01R to +0.36R)

### no_be

- Expectancy: **-0.34R** per position (95% interval -0.64R to +0.28R); -$4.60 per position
- Verdict: too early to tell (75 positions, 57 losses, win rate 23%)
- Viable: no (gross -30.1 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 48% of the positive net
- Net -$345.00; at 1.5x slippage -$365.40; at 2x -$385.80
- Max drawdown $298.50 (25.7%, equity); liquidations 0; fees $64.52; funding paid +$0.00
- Skips: bias 3706, used 1663, regime 1553, room 1446, structure 975, event 300, symbol_open 263, extension 55
- Against base (same entries): 74 shared, mean difference +0.02R (99.7% interval -0.14R to +0.29R)

### quick

- Expectancy: **-0.23R** per position (95% interval -0.57R to +0.37R); -$3.43 per position
- Verdict: too early to tell (80 positions, 55 losses, win rate 29%)
- Viable: no (gross -13.6 bps vs costs 16.9 bps per position)
- Concentration: WIF carries 55% of the positive net
- Net -$274.15; at 1.5x slippage -$295.62; at 2x -$317.10
- Max drawdown $322.01 (27.4%, equity); liquidations 0; fees $69.56; funding paid +$0.00
- Skips: bias 3704, used 1657, regime 1553, room 1445, structure 975, event 299, symbol_open 260, extension 55
- Against base (same entries): 77 shared, mean difference +0.09R (99.7% interval +0.00R to +0.30R)

### ride

- Expectancy: **-0.32R** per position (95% interval -0.60R to +0.12R); -$4.22 per position
- Verdict: too early to tell (78 positions, 54 losses, win rate 29%)
- Viable: no (gross -26.8 bps vs costs 16.9 bps per position)
- Concentration: WIF carries 71% of the positive net (concentrated)
- Net -$329.16; at 1.5x slippage -$350.26; at 2x -$371.36
- Max drawdown $248.21 (22.0%, equity); liquidations 0; fees $66.53; funding paid +$0.00
- Skips: bias 3704, used 1661, regime 1553, room 1445, structure 975, event 299, symbol_open 261, extension 55
- Against base (same entries): 78 shared, mean difference +0.00R (99.7% interval +0.00R to +0.00R)

### fixed10

- Expectancy: **-0.53R** per position (95% interval -0.73R to -0.19R); -$6.27 per position
- Verdict: too early to tell (58 positions, 42 losses, win rate 25%)
- Viable: no (gross -52.7 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$363.59; at 1.5x slippage -$382.09; at 2x -$400.59
- Max drawdown $225.31 (21.2%, equity); liquidations 0; fees $57.98; funding paid +$0.00
- Skips: bias 3703, used 1649, regime 1552, room 1442, structure 975, event 299, symbol_open 182, loss_cap 90
- Against base: base took 25 it refused (mean +0.21R); it took 5 base did not (mean -0.12R)

### conviction

- Expectancy: **-0.21R** per position (95% interval -0.42R to +0.08R); -$1.67 per position
- Verdict: too early to tell (59 positions, 36 losses, win rate 38%)
- Viable: no (gross -15.8 bps vs costs 16.9 bps per position)
- Concentration: PUMP carries 57% of the positive net
- Net -$98.78; at 1.5x slippage -$110.26; at 2x -$121.75
- Max drawdown $213.87 (19.2%, equity); liquidations 0; fees $35.62; funding paid +$0.00
- Skips: bias 3704, used 1650, regime 1554, room 1444, structure 972, event 299, symbol_open 147, band 142
- Against base: base took 36 it refused (mean -0.53R); it took 17 base did not (mean -0.36R)

### scale

- Expectancy: **-0.24R** per position (95% interval -0.49R to +0.15R); -$3.40 per position
- Verdict: too early to tell (78 positions, 52 losses, win rate 32%)
- Viable: no (gross -16.8 bps vs costs 16.9 bps per position)
- Concentration: WIF carries 51% of the positive net
- Net -$264.83; at 1.5x slippage -$283.87; at 2x -$302.91
- Max drawdown $265.32 (23.9%, equity); liquidations 0; fees $64.03; funding paid +$0.00
- Skips: bias 3704, used 1660, regime 1552, room 1445, structure 975, event 299, symbol_open 261, extension 55
- Against base (same entries): 78 shared, mean difference +0.08R (99.7% interval -0.08R to +0.29R)

### flat_events

- Expectancy: **-0.32R** per position (95% interval -0.60R to +0.12R); -$4.22 per position
- Verdict: too early to tell (78 positions, 54 losses, win rate 29%)
- Viable: no (gross -26.8 bps vs costs 16.9 bps per position)
- Concentration: WIF carries 71% of the positive net (concentrated)
- Net -$329.16; at 1.5x slippage -$350.26; at 2x -$371.36
- Max drawdown $248.21 (22.0%, equity); liquidations 0; fees $66.53; funding paid +$0.00
- Skips: bias 3704, used 1661, regime 1553, room 1445, structure 975, event 299, symbol_open 261, extension 55
- Against base (same entries): 78 shared, mean difference +0.00R (99.7% interval +0.00R to +0.00R)

### night

- Expectancy: **-0.33R** per position (95% interval -1.00R to +0.06R); -$3.08 per position
- Verdict: too early to tell (17 positions, 10 losses, win rate 41%)
- Viable: no (gross -32.9 bps vs costs 16.9 bps per position)
- Concentration: BTC carries 38% of the positive net
- Net -$52.31; at 1.5x slippage -$57.21; at 2x -$62.11
- Max drawdown $118.15 (11.1%, equity); liquidations 0; fees $13.99; funding paid +$0.00
- Skips: bias 3703, used 1647, regime 1551, room 1442, structure 973, hours 313, event 299, extension 55
- Against base: base took 73 it refused (mean -0.32R); it took 12 base did not (mean -0.33R)

### swing

- Expectancy: **-0.24R** per position (interval n/a (under 10 positions with an R, or one day)); -$4.26 per position
- Verdict: too early to tell (6 positions, 5 losses, win rate 17%)
- Viable: no (gross -135.8 bps vs costs 16.2 bps per position)
- Concentration: PUMP carries 100% of the positive net (concentrated)
- Net -$25.58; at 1.5x slippage -$25.87; at 2x -$26.16
- Max drawdown $47.62 (4.7%, equity); liquidations 0; fees $1.44; funding paid +$0.00
- Skips: kind 8151, used 1646, event 299, cascade 51, symbol_open 2
- Against base: base took 78 it refused (mean -0.32R); it took 6 base did not (mean -0.24R)

### swing1h

- Expectancy: **-0.52R** per position (interval n/a (under 10 positions with an R, or one day)); -$9.20 per position
- Verdict: too early to tell (7 positions, 6 losses, win rate 14%)
- Viable: no (gross -162.5 bps vs costs 16.6 bps per position)
- Concentration: PUMP carries 100% of the positive net (concentrated)
- Net -$64.39; at 1.5x slippage -$65.34; at 2x -$66.28
- Max drawdown $109.48 (10.6%, equity); liquidations 0; fees $3.27; funding paid +$0.00
- Skips: kind 8149, used 1646, event 299, cascade 51, symbol_open 3
- Against base: base took 78 it refused (mean -0.32R); it took 7 base did not (mean -0.52R)

## How the losers ended

```
How the losers ended (positions closed at a loss)
base: 54 losers of 78 positions · stop hit 43 (avg -0.98R) · liquidated 0 (avg n/a) · other 11 (end_of_data 6, time 5)
  BTC: 6 · stop hit 5 · liquidated 0 · other 1
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 6 · stop hit 4 · liquidated 0 · other 2
  ETH: 5 · stop hit 4 · liquidated 0 · other 1
  FARTCOIN: 3 · stop hit 2 · liquidated 0 · other 1
  HYPE: 4 · stop hit 3 · liquidated 0 · other 1
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 5 · stop hit 4 · liquidated 0 · other 1
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 4 · stop hit 3 · liquidated 0 · other 1
  XRP: 3 · stop hit 2 · liquidated 0 · other 1
  ZEC: 3 · stop hit 2 · liquidated 0 · other 1
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
loose: 49 losers of 84 positions · stop hit 38 (avg -0.96R) · liquidated 0 (avg n/a) · other 11 (end_of_data 6, time 5)
  BTC: 5 · stop hit 4 · liquidated 0 · other 1
  DOGE: 2 · stop hit 1 · liquidated 0 · other 1
  ENA: 3 · stop hit 0 · liquidated 0 · other 3
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 3 · stop hit 2 · liquidated 0 · other 1
  NEAR: 6 · stop hit 6 · liquidated 0 · other 0
  ONDO: 2 · stop hit 2 · liquidated 0 · other 0
  PUMP: 5 · stop hit 4 · liquidated 0 · other 1
  SOL: 4 · stop hit 4 · liquidated 0 · other 0
  TRUMP: 3 · stop hit 3 · liquidated 0 · other 0
  WIF: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 3 · stop hit 3 · liquidated 0 · other 0
  XRP: 3 · stop hit 2 · liquidated 0 · other 1
  ZEC: 6 · stop hit 3 · liquidated 0 · other 3
  kPEPE: 1 · stop hit 1 · liquidated 0 · other 0
score70: 14 losers of 28 positions · stop hit 13 (avg -0.94R) · liquidated 0 (avg n/a) · other 1 (end_of_data 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 2 · stop hit 2 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  ETH: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 2 · stop hit 2 · liquidated 0 · other 0
  NEAR: 1 · stop hit 0 · liquidated 0 · other 1
  ONDO: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 2 · stop hit 2 · liquidated 0 · other 0
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  XRP: 1 · stop hit 1 · liquidated 0 · other 0
score80: 3 losers of 3 positions · stop hit 3 (avg -0.69R) · liquidated 0 (avg n/a) · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  ENA: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 1 · stop hit 1 · liquidated 0 · other 0
confirm: 46 losers of 71 positions · stop hit 36 (avg -0.96R) · liquidated 0 (avg n/a) · other 10 (end_of_data 6, time 4)
  BTC: 3 · stop hit 3 · liquidated 0 · other 0
  DOGE: 5 · stop hit 4 · liquidated 0 · other 1
  ENA: 5 · stop hit 3 · liquidated 0 · other 2
  ETH: 5 · stop hit 4 · liquidated 0 · other 1
  FARTCOIN: 2 · stop hit 1 · liquidated 0 · other 1
  HYPE: 4 · stop hit 3 · liquidated 0 · other 1
  NEAR: 4 · stop hit 3 · liquidated 0 · other 1
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 4 · stop hit 3 · liquidated 0 · other 1
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 1 · liquidated 0 · other 1
  XRP: 2 · stop hit 1 · liquidated 0 · other 1
  ZEC: 2 · stop hit 2 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
stop5m: 204 losers of 232 positions · stop hit 201 (avg -1.00R) · liquidated 0 (avg n/a) · other 3 (end_of_data 2, time 1)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  DOGE: 8 · stop hit 8 · liquidated 0 · other 0
  ENA: 19 · stop hit 19 · liquidated 0 · other 0
  ETH: 13 · stop hit 12 · liquidated 0 · other 1
  FARTCOIN: 14 · stop hit 14 · liquidated 0 · other 0
  HYPE: 18 · stop hit 18 · liquidated 0 · other 0
  NEAR: 12 · stop hit 12 · liquidated 0 · other 0
  ONDO: 10 · stop hit 10 · liquidated 0 · other 0
  PUMP: 10 · stop hit 9 · liquidated 0 · other 1
  SOL: 9 · stop hit 9 · liquidated 0 · other 0
  TRUMP: 11 · stop hit 11 · liquidated 0 · other 0
  WIF: 9 · stop hit 9 · liquidated 0 · other 0
  WLD: 14 · stop hit 14 · liquidated 0 · other 0
  XRP: 12 · stop hit 11 · liquidated 0 · other 1
  ZEC: 12 · stop hit 12 · liquidated 0 · other 0
  kPEPE: 17 · stop hit 17 · liquidated 0 · other 0
retest: 53 losers of 72 positions · stop hit 46 (avg -0.98R) · liquidated 0 (avg n/a) · other 7 (end_of_data 4, time 3)
  BTC: 6 · stop hit 5 · liquidated 0 · other 1
  DOGE: 2 · stop hit 1 · liquidated 0 · other 1
  ENA: 6 · stop hit 5 · liquidated 0 · other 1
  ETH: 4 · stop hit 3 · liquidated 0 · other 1
  FARTCOIN: 2 · stop hit 2 · liquidated 0 · other 0
  HYPE: 5 · stop hit 4 · liquidated 0 · other 1
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 4 · stop hit 4 · liquidated 0 · other 0
  PUMP: 3 · stop hit 3 · liquidated 0 · other 0
  SOL: 3 · stop hit 3 · liquidated 0 · other 0
  TRUMP: 4 · stop hit 4 · liquidated 0 · other 0
  WLD: 4 · stop hit 3 · liquidated 0 · other 1
  XRP: 2 · stop hit 2 · liquidated 0 · other 0
  ZEC: 3 · stop hit 2 · liquidated 0 · other 1
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
no_be: 57 losers of 75 positions · stop hit 46 (avg -0.95R) · liquidated 0 (avg n/a) · other 11 (end_of_data 6, time 5)
  BTC: 6 · stop hit 5 · liquidated 0 · other 1
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 7 · stop hit 5 · liquidated 0 · other 2
  ETH: 6 · stop hit 5 · liquidated 0 · other 1
  FARTCOIN: 2 · stop hit 1 · liquidated 0 · other 1
  HYPE: 4 · stop hit 3 · liquidated 0 · other 1
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 5 · stop hit 4 · liquidated 0 · other 1
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 4 · stop hit 3 · liquidated 0 · other 1
  XRP: 3 · stop hit 2 · liquidated 0 · other 1
  ZEC: 3 · stop hit 2 · liquidated 0 · other 1
  kPEPE: 3 · stop hit 3 · liquidated 0 · other 0
quick: 55 losers of 80 positions · stop hit 44 (avg -0.98R) · liquidated 0 (avg n/a) · other 11 (end_of_data 6, time 5)
  BTC: 6 · stop hit 5 · liquidated 0 · other 1
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 6 · stop hit 4 · liquidated 0 · other 2
  ETH: 5 · stop hit 4 · liquidated 0 · other 1
  FARTCOIN: 3 · stop hit 2 · liquidated 0 · other 1
  HYPE: 4 · stop hit 3 · liquidated 0 · other 1
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 4 · stop hit 3 · liquidated 0 · other 1
  SOL: 3 · stop hit 3 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 4 · stop hit 3 · liquidated 0 · other 1
  XRP: 3 · stop hit 2 · liquidated 0 · other 1
  ZEC: 3 · stop hit 2 · liquidated 0 · other 1
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
ride: 54 losers of 78 positions · stop hit 43 (avg -0.98R) · liquidated 0 (avg n/a) · other 11 (end_of_data 6, time 5)
  BTC: 6 · stop hit 5 · liquidated 0 · other 1
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 6 · stop hit 4 · liquidated 0 · other 2
  ETH: 5 · stop hit 4 · liquidated 0 · other 1
  FARTCOIN: 3 · stop hit 2 · liquidated 0 · other 1
  HYPE: 4 · stop hit 3 · liquidated 0 · other 1
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 5 · stop hit 4 · liquidated 0 · other 1
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 4 · stop hit 3 · liquidated 0 · other 1
  XRP: 3 · stop hit 2 · liquidated 0 · other 1
  ZEC: 3 · stop hit 2 · liquidated 0 · other 1
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
fixed10: 42 losers of 58 positions · stop hit 34 (avg -1.02R) · liquidated 0 (avg n/a) · other 8 (end_of_data 5, time 3)
  BTC: 6 · stop hit 5 · liquidated 0 · other 1
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 4 · stop hit 3 · liquidated 0 · other 1
  ETH: 5 · stop hit 4 · liquidated 0 · other 1
  HYPE: 3 · stop hit 2 · liquidated 0 · other 1
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 2 · stop hit 2 · liquidated 0 · other 0
  PUMP: 4 · stop hit 3 · liquidated 0 · other 1
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 1 · stop hit 1 · liquidated 0 · other 0
  XRP: 3 · stop hit 2 · liquidated 0 · other 1
  ZEC: 1 · stop hit 0 · liquidated 0 · other 1
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
conviction: 36 losers of 59 positions · stop hit 31 (avg -0.94R) · liquidated 0 (avg n/a) · other 5 (end_of_data 3, time 2)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 4 · stop hit 3 · liquidated 0 · other 1
  ETH: 2 · stop hit 2 · liquidated 0 · other 0
  FARTCOIN: 1 · stop hit 1 · liquidated 0 · other 0
  HYPE: 2 · stop hit 2 · liquidated 0 · other 0
  NEAR: 2 · stop hit 1 · liquidated 0 · other 1
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 3 · stop hit 3 · liquidated 0 · other 0
  SOL: 2 · stop hit 2 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 2 · stop hit 1 · liquidated 0 · other 1
  ZEC: 3 · stop hit 2 · liquidated 0 · other 1
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
scale: 52 losers of 78 positions · stop hit 41 (avg -0.93R) · liquidated 0 (avg n/a) · other 11 (end_of_data 6, time 5)
  BTC: 6 · stop hit 5 · liquidated 0 · other 1
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 6 · stop hit 4 · liquidated 0 · other 2
  ETH: 5 · stop hit 4 · liquidated 0 · other 1
  FARTCOIN: 3 · stop hit 2 · liquidated 0 · other 1
  HYPE: 4 · stop hit 3 · liquidated 0 · other 1
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 4 · stop hit 3 · liquidated 0 · other 1
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 2 · stop hit 1 · liquidated 0 · other 1
  XRP: 4 · stop hit 3 · liquidated 0 · other 1
  ZEC: 3 · stop hit 2 · liquidated 0 · other 1
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
flat_events: 54 losers of 78 positions · stop hit 43 (avg -0.98R) · liquidated 0 (avg n/a) · other 11 (end_of_data 6, time 5)
  BTC: 6 · stop hit 5 · liquidated 0 · other 1
  DOGE: 4 · stop hit 3 · liquidated 0 · other 1
  ENA: 6 · stop hit 4 · liquidated 0 · other 2
  ETH: 5 · stop hit 4 · liquidated 0 · other 1
  FARTCOIN: 3 · stop hit 2 · liquidated 0 · other 1
  HYPE: 4 · stop hit 3 · liquidated 0 · other 1
  NEAR: 3 · stop hit 3 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 5 · stop hit 4 · liquidated 0 · other 1
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  TRUMP: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 4 · stop hit 3 · liquidated 0 · other 1
  XRP: 3 · stop hit 2 · liquidated 0 · other 1
  ZEC: 3 · stop hit 2 · liquidated 0 · other 1
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
night: 10 losers of 17 positions · stop hit 10 (avg -0.90R) · liquidated 0 (avg n/a) · other 0
  BTC: 1 · stop hit 1 · liquidated 0 · other 0
  DOGE: 1 · stop hit 1 · liquidated 0 · other 0
  NEAR: 1 · stop hit 1 · liquidated 0 · other 0
  PUMP: 1 · stop hit 1 · liquidated 0 · other 0
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
  WLD: 1 · stop hit 1 · liquidated 0 · other 0
  XRP: 2 · stop hit 2 · liquidated 0 · other 0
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
| event | 181 | 173 | -0.93R | 5347 | -0.56R |
| regime | 2588 | 1952 | -0.55R | 2940 | -0.60R |
| bias | 2422 | 1792 | -0.54R | 3106 | -0.60R |
| structure | 2683 | 1979 | -0.53R | 2845 | -0.62R |
| daily | 850 | 593 | -0.48R | 4678 | -0.59R |
| cascade | 41 | 39 | -0.95R | 5487 | -0.57R |
| chase | 15 | 10 | -0.51R | 5513 | -0.58R |
| extension | 75 | 72 | -0.95R | 5453 | -0.57R |
| leader | 40 | 34 | -0.69R | 5488 | -0.57R |

| book | refused | refused losses | refused mean R | kept | kept mean R |
|---|---|---|---|---|---|
| base | 5252 | 3999 | -0.57R | 276 | -0.59R |
| loose | 5024 | 3829 | -0.58R | 504 | -0.56R |
| score70 | 5471 | 4166 | -0.58R | 57 | -0.57R |
| score80 | 5525 | 4204 | -0.57R | 3 | -0.69R |
| confirm | 5347 | 4075 | -0.58R | 181 | -0.55R |
| stop5m | 4675 | 3550 | -0.57R | 853 | -0.61R |
| retest | 5252 | 3999 | -0.57R | 276 | -0.59R |
| no_be | 5252 | 3999 | -0.57R | 276 | -0.59R |
| quick | 5252 | 3999 | -0.57R | 276 | -0.59R |
| ride | 5252 | 3999 | -0.57R | 276 | -0.59R |
| fixed10 | 5342 | 4057 | -0.57R | 186 | -0.68R |
| conviction | 5350 | 4084 | -0.58R | 178 | -0.49R |
| scale | 5252 | 3999 | -0.57R | 276 | -0.59R |
| flat_events | 5252 | 3999 | -0.57R | 276 | -0.59R |
| night | 5473 | 4172 | -0.58R | 55 | -0.40R |
| swing | 5528 | 4207 | -0.58R | 0 | n/a |
| swing1h | 5528 | 4207 | -0.58R | 0 | n/a |

