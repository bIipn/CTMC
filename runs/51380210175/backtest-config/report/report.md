# Perps backtest · paper only

Period: 2026-10-01 00:00 UTC to 2026-12-01 00:00 UTC (seam 2026-09-30 00:00 UTC) · venue binance · symbols BTC, ETH, SOL, DOGE, kPEPE, WIF, FARTCOIN, TRUMP, HYPE, ZEC, XRP, NEAR, PUMP, ENA, ONDO, WLD · decisions on 1m bars

events: fixed windows (entries only), event exits off: no calendar

Inputs the backtest lacks compared with live: news, order book, liquidations, polymarket.

- BTC: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes
- ETH: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes
- SOL: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes
- DOGE: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes
- kPEPE: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 39
- WIF: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 47
- FARTCOIN: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 58
- TRUMP: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 59
- HYPE: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 63
- ZEC: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes
- XRP: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes
- NEAR: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes
- PUMP: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 62
- ENA: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 50
- ONDO: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 47
- WLD: 89280 1m bars, 0 empty minutes confirmed, 0 gap minutes; files not listed yet: 1d 41

## Books

R per position after fees, slippage and funding comes first; dollars beside it. A book is judged only with at least 100 positions and 30 losses.

### base

- Expectancy: **-0.09R** per position (95% interval -0.23R to +0.06R); -$1.04 per position
- Verdict: judged (1311 positions, 859 losses, win rate 33%)
- Viable: no (gross -7.5 bps vs costs 17.0 bps per position)
- Concentration: ENA carries 55% of the positive net
- Net -$1,361.45; at 1.5x slippage -$1,695.89; at 2x -$2,030.34
- Max drawdown $1,510.59 (63.9%, equity); liquidations 0; fees $1,029.96; funding paid +$9.65
- Skips: bias 85042, room 30304, regime 30090, used 27103, structure 24026, event 8375, symbol_open 6803, extension 2462

### loose

- Expectancy: **-0.11R** per position (95% interval -0.24R to +0.03R); -$1.14 per position
- Verdict: judged (1628 positions, 1050 losses, win rate 34%)
- Viable: no (gross -9.1 bps vs costs 17.0 bps per position)
- Concentration: ENA carries 52% of the positive net
- Net -$1,861.01; at 1.5x slippage -$2,281.36; at 2x -$2,701.70
- Max drawdown $1,482.54 (61.8%, equity); liquidations 0; fees $1,293.93; funding paid +$6.69
- Skips: bias 85058, room 67414, used 27165, symbol_open 10806, score 10362, event 8381, max_open 3946, extension 3042
- Against base: base took 866 it refused (mean -0.10R); it took 1183 base did not (mean -0.12R)

### score70

- Expectancy: **-0.18R** per position (95% interval -0.37R to +0.04R); -$2.13 per position
- Verdict: judged (565 positions, 395 losses, win rate 29%)
- Viable: no (gross -19.0 bps vs costs 17.1 bps per position)
- Concentration: ENA carries 94% of the positive net (concentrated)
- Net -$1,202.89; at 1.5x slippage -$1,346.41; at 2x -$1,489.93
- Max drawdown $1,224.40 (59.0%, equity); liquidations 0; fees $431.26; funding paid -$0.36
- Skips: bias 84999, room 30283, regime 30083, used 27034, structure 24021, score 8807, event 8368, extension 2461
- Against base: base took 1166 it refused (mean -0.09R); it took 420 base did not (mean -0.20R)

### score80

- Expectancy: **-0.24R** per position (95% interval -0.67R to +0.28R); -$2.56 per position
- Verdict: too early to tell (73 positions, 52 losses, win rate 28%)
- Viable: no (gross -13.2 bps vs costs 17.1 bps per position)
- Concentration: WIF carries 41% of the positive net
- Net -$186.67; at 1.5x slippage -$206.10; at 2x -$225.53
- Max drawdown $232.32 (18.6%, equity); liquidations 0; fees $56.86; funding paid -$0.56
- Skips: bias 84990, room 30254, regime 30068, used 26935, structure 24010, score 10644, event 8362, extension 2461
- Against base: base took 1297 it refused (mean -0.09R); it took 59 base did not (mean -0.10R)

### confirm

- Expectancy: **-0.13R** per position (95% interval -0.25R to +0.03R); -$1.37 per position
- Verdict: judged (1214 positions, 812 losses, win rate 32%)
- Viable: no (gross -11.1 bps vs costs 17.0 bps per position)
- Concentration: TRUMP carries 59% of the positive net
- Net -$1,661.95; at 1.5x slippage -$1,973.33; at 2x -$2,284.71
- Max drawdown $1,232.11 (57.3%, equity); liquidations 0; fees $956.34; funding paid +$9.51
- Skips: bias 85040, room 30311, regime 30095, used 27123, structure 24026, event 8375, symbol_open 4571, confirm 3027
- Against base: base took 472 it refused (mean -0.20R); it took 375 base did not (mean -0.33R)

### stop5m

- Expectancy: **-0.38R** per position (95% interval -0.51R to -0.24R); -$2.55 per position
- Verdict: judged (3357 positions, 2809 losses, win rate 14%)
- Viable: no (gross -12.3 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$8,548.77; at 1.5x slippage -$9,930.85; at 2x -$11,312.92
- Max drawdown $2,454.85 (73.5%, equity); liquidations 0; fees $3,963.89; funding paid +$15.72
- Skips: bias 85293, regime 30332, used 29030, structure 24041, room 13217, symbol_open 12911, event 8501, max_open 3776
- Against base (same entries): 624 shared, mean difference -0.18R (99.6% interval -0.34R to +0.02R)

### retest

- Expectancy: **-0.05R** per position (95% interval -0.20R to +0.12R); -$0.47 per position
- Verdict: judged (1234 positions, 785 losses, win rate 35%)
- Viable: no (gross -1.1 bps vs costs 12.7 bps per position)
- Concentration: WLD carries 23% of the positive net
- Net -$583.03; at 1.5x slippage -$822.55; at 2x -$1,062.06
- Max drawdown $1,270.16 (47.5%, equity); liquidations 0; fees $752.20; funding paid +$8.16
- Skips: bias 85035, room 30300, regime 30095, used 27089, structure 24024, event 8379, symbol_open 6742, extension 2461
- Against base (same entries): 992 shared, mean difference +0.12R (99.6% interval +0.08R to +0.17R)

### no_be

- Expectancy: **-0.11R** per position (95% interval -0.26R to +0.06R); -$1.26 per position
- Verdict: judged (1264 positions, 876 losses, win rate 29%)
- Viable: no (gross -11.9 bps vs costs 17.0 bps per position)
- Concentration: TRUMP carries 57% of the positive net
- Net -$1,590.68; at 1.5x slippage -$1,915.56; at 2x -$2,240.45
- Max drawdown $1,337.32 (60.3%, equity); liquidations 0; fees $998.73; funding paid +$9.30
- Skips: bias 85064, room 30307, regime 30090, used 27146, structure 24026, event 8375, symbol_open 6722, extension 2462
- Against base (same entries): 1224 shared, mean difference -0.01R (99.6% interval -0.05R to +0.05R)

### quick

- Expectancy: **-0.11R** per position (95% interval -0.25R to +0.04R); -$1.38 per position
- Verdict: judged (1437 positions, 934 losses, win rate 33%)
- Viable: no (gross -10.0 bps vs costs 17.0 bps per position)
- Concentration: TRUMP carries 78% of the positive net (concentrated)
- Net -$1,978.29; at 1.5x slippage -$2,327.59; at 2x -$2,676.90
- Max drawdown $1,288.17 (60.2%, equity); liquidations 0; fees $1,122.72; funding paid +$7.10
- Skips: bias 85039, room 30309, regime 30093, used 27135, structure 24028, event 8373, symbol_open 6817, extension 2462
- Against base (same entries): 1251 shared, mean difference -0.03R (99.6% interval -0.11R to +0.03R)

### ride

- Expectancy: **-0.09R** per position (95% interval -0.23R to +0.06R); -$1.04 per position
- Verdict: judged (1310 positions, 858 losses, win rate 33%)
- Viable: no (gross -7.5 bps vs costs 17.0 bps per position)
- Concentration: ENA carries 55% of the positive net
- Net -$1,360.83; at 1.5x slippage -$1,695.18; at 2x -$2,029.52
- Max drawdown $1,517.95 (64.2%, equity); liquidations 0; fees $1,029.46; funding paid +$9.71
- Skips: bias 85042, room 30304, regime 30090, used 27103, structure 24026, event 8375, symbol_open 6804, extension 2462
- Against base (same entries): 1310 shared, mean difference -0.00R (99.6% interval -0.00R to +0.00R)

### fixed10

- Expectancy: **-0.11R** per position (95% interval -0.29R to +0.11R); -$1.05 per position
- Verdict: judged (800 positions, 526 losses, win rate 32%)
- Viable: no (gross -0.4 bps vs costs 17.0 bps per position)
- Concentration: ENA carries 71% of the positive net (concentrated)
- Net -$836.04; at 1.5x slippage -$1,098.19; at 2x -$1,360.34
- Max drawdown $1,181.52 (50.4%, equity); liquidations 0; fees $798.86; funding paid +$8.25
- Skips: bias 85022, room 30284, regime 30080, used 27067, structure 24020, event 8371, symbol_open 3850, loss_cap 3535
- Against base: base took 738 it refused (mean -0.13R); it took 227 base did not (mean -0.24R)

### conviction

- Expectancy: **-0.13R** per position (95% interval -0.27R to +0.04R); -$1.16 per position
- Verdict: judged (1067 positions, 707 losses, win rate 33%)
- Viable: no (gross -12.8 bps vs costs 17.0 bps per position)
- Concentration: TRUMP carries 75% of the positive net (concentrated)
- Net -$1,242.88; at 1.5x slippage -$1,445.32; at 2x -$1,647.76
- Max drawdown $1,403.30 (62.3%, equity); liquidations 0; fees $622.63; funding paid +$4.61
- Skips: bias 85030, room 30306, regime 30089, used 27109, structure 24022, event 8370, band 3971, symbol_open 3958
- Against base: base took 702 it refused (mean -0.14R); it took 458 base did not (mean -0.24R)

### scale

- Expectancy: **-0.12R** per position (95% interval -0.23R to +0.01R); -$1.34 per position
- Verdict: judged (1307 positions, 825 losses, win rate 36%)
- Viable: no (gross -11.2 bps vs costs 17.0 bps per position)
- Concentration: TRUMP carries 100% of the positive net (concentrated)
- Net -$1,757.34; at 1.5x slippage -$2,057.21; at 2x -$2,357.08
- Max drawdown $1,282.27 (60.6%, equity); liquidations 0; fees $984.35; funding paid +$6.16
- Skips: bias 85036, room 30307, regime 30091, used 27110, structure 24025, event 8375, symbol_open 6777, extension 2462
- Against base (same entries): 1277 shared, mean difference -0.02R (99.6% interval -0.09R to +0.03R)

### flat_events

- Expectancy: **-0.09R** per position (95% interval -0.23R to +0.06R); -$1.04 per position
- Verdict: judged (1311 positions, 859 losses, win rate 33%)
- Viable: no (gross -7.5 bps vs costs 17.0 bps per position)
- Concentration: ENA carries 55% of the positive net
- Net -$1,361.45; at 1.5x slippage -$1,695.89; at 2x -$2,030.34
- Max drawdown $1,510.59 (63.9%, equity); liquidations 0; fees $1,029.96; funding paid +$9.65
- Skips: bias 85042, room 30304, regime 30090, used 27103, structure 24026, event 8375, symbol_open 6803, extension 2462
- Against base (same entries): 1311 shared, mean difference +0.00R (99.6% interval +0.00R to +0.00R)

### night

- Expectancy: **-0.09R** per position (95% interval -0.36R to +0.23R); -$1.01 per position
- Verdict: judged (394 positions, 263 losses, win rate 31%)
- Viable: no (gross -0.8 bps vs costs 17.0 bps per position)
- Concentration: ENA carries 78% of the positive net (concentrated)
- Net -$399.28; at 1.5x slippage -$511.16; at 2x -$623.03
- Max drawdown $626.26 (33.4%, equity); liquidations 0; fees $328.97; funding paid +$2.31
- Skips: bias 85017, room 30259, regime 30075, used 27012, structure 24024, event 8369, hours 8162, extension 2462
- Against base: base took 1109 it refused (mean -0.09R); it took 192 base did not (mean -0.09R)

## How the losers ended

```
How the losers ended (positions closed at a loss)
base: 859 losers of 1311 positions · stop hit 759 (avg -0.97R) · liquidated 0 (avg n/a) · other 100 (end_of_data 3, time 97)
  BTC: 43 · stop hit 32 · liquidated 0 · other 11
  DOGE: 55 · stop hit 44 · liquidated 0 · other 11
  ENA: 55 · stop hit 52 · liquidated 0 · other 3
  ETH: 44 · stop hit 36 · liquidated 0 · other 8
  FARTCOIN: 59 · stop hit 51 · liquidated 0 · other 8
  HYPE: 67 · stop hit 63 · liquidated 0 · other 4
  NEAR: 59 · stop hit 53 · liquidated 0 · other 6
  ONDO: 64 · stop hit 55 · liquidated 0 · other 9
  PUMP: 47 · stop hit 44 · liquidated 0 · other 3
  SOL: 56 · stop hit 47 · liquidated 0 · other 9
  TRUMP: 48 · stop hit 42 · liquidated 0 · other 6
  WIF: 56 · stop hit 52 · liquidated 0 · other 4
  WLD: 56 · stop hit 49 · liquidated 0 · other 7
  XRP: 46 · stop hit 42 · liquidated 0 · other 4
  ZEC: 52 · stop hit 48 · liquidated 0 · other 4
  kPEPE: 52 · stop hit 49 · liquidated 0 · other 3
loose: 1050 losers of 1628 positions · stop hit 935 (avg -0.97R) · liquidated 0 (avg n/a) · other 115 (end_of_data 2, time 113)
  BTC: 55 · stop hit 40 · liquidated 0 · other 15
  DOGE: 63 · stop hit 54 · liquidated 0 · other 9
  ENA: 72 · stop hit 70 · liquidated 0 · other 2
  ETH: 46 · stop hit 36 · liquidated 0 · other 10
  FARTCOIN: 68 · stop hit 60 · liquidated 0 · other 8
  HYPE: 77 · stop hit 71 · liquidated 0 · other 6
  NEAR: 75 · stop hit 68 · liquidated 0 · other 7
  ONDO: 72 · stop hit 62 · liquidated 0 · other 10
  PUMP: 70 · stop hit 67 · liquidated 0 · other 3
  SOL: 60 · stop hit 50 · liquidated 0 · other 10
  TRUMP: 63 · stop hit 56 · liquidated 0 · other 7
  WIF: 69 · stop hit 64 · liquidated 0 · other 5
  WLD: 75 · stop hit 67 · liquidated 0 · other 8
  XRP: 55 · stop hit 48 · liquidated 0 · other 7
  ZEC: 66 · stop hit 60 · liquidated 0 · other 6
  kPEPE: 64 · stop hit 62 · liquidated 0 · other 2
score70: 395 losers of 565 positions · stop hit 365 (avg -0.97R) · liquidated 0 (avg n/a) · other 30 (time 30)
  BTC: 31 · stop hit 26 · liquidated 0 · other 5
  DOGE: 28 · stop hit 25 · liquidated 0 · other 3
  ENA: 26 · stop hit 25 · liquidated 0 · other 1
  ETH: 19 · stop hit 16 · liquidated 0 · other 3
  FARTCOIN: 23 · stop hit 20 · liquidated 0 · other 3
  HYPE: 33 · stop hit 33 · liquidated 0 · other 0
  NEAR: 27 · stop hit 25 · liquidated 0 · other 2
  ONDO: 31 · stop hit 30 · liquidated 0 · other 1
  PUMP: 22 · stop hit 21 · liquidated 0 · other 1
  SOL: 35 · stop hit 31 · liquidated 0 · other 4
  TRUMP: 14 · stop hit 14 · liquidated 0 · other 0
  WIF: 18 · stop hit 18 · liquidated 0 · other 0
  WLD: 27 · stop hit 26 · liquidated 0 · other 1
  XRP: 24 · stop hit 21 · liquidated 0 · other 3
  ZEC: 21 · stop hit 19 · liquidated 0 · other 2
  kPEPE: 16 · stop hit 15 · liquidated 0 · other 1
score80: 52 losers of 73 positions · stop hit 50 (avg -0.95R) · liquidated 0 (avg n/a) · other 2 (time 2)
  BTC: 5 · stop hit 5 · liquidated 0 · other 0
  DOGE: 4 · stop hit 4 · liquidated 0 · other 0
  ENA: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  FARTCOIN: 3 · stop hit 3 · liquidated 0 · other 0
  HYPE: 4 · stop hit 4 · liquidated 0 · other 0
  NEAR: 2 · stop hit 2 · liquidated 0 · other 0
  ONDO: 3 · stop hit 3 · liquidated 0 · other 0
  PUMP: 3 · stop hit 3 · liquidated 0 · other 0
  SOL: 4 · stop hit 3 · liquidated 0 · other 1
  TRUMP: 1 · stop hit 1 · liquidated 0 · other 0
  WIF: 2 · stop hit 2 · liquidated 0 · other 0
  WLD: 2 · stop hit 2 · liquidated 0 · other 0
  XRP: 8 · stop hit 7 · liquidated 0 · other 1
  ZEC: 2 · stop hit 2 · liquidated 0 · other 0
  kPEPE: 2 · stop hit 2 · liquidated 0 · other 0
confirm: 812 losers of 1214 positions · stop hit 715 (avg -0.97R) · liquidated 0 (avg n/a) · other 97 (end_of_data 2, time 95)
  BTC: 49 · stop hit 36 · liquidated 0 · other 13
  DOGE: 57 · stop hit 46 · liquidated 0 · other 11
  ENA: 52 · stop hit 50 · liquidated 0 · other 2
  ETH: 37 · stop hit 31 · liquidated 0 · other 6
  FARTCOIN: 51 · stop hit 45 · liquidated 0 · other 6
  HYPE: 63 · stop hit 60 · liquidated 0 · other 3
  NEAR: 59 · stop hit 52 · liquidated 0 · other 7
  ONDO: 53 · stop hit 47 · liquidated 0 · other 6
  PUMP: 44 · stop hit 40 · liquidated 0 · other 4
  SOL: 50 · stop hit 40 · liquidated 0 · other 10
  TRUMP: 46 · stop hit 39 · liquidated 0 · other 7
  WIF: 46 · stop hit 43 · liquidated 0 · other 3
  WLD: 57 · stop hit 50 · liquidated 0 · other 7
  XRP: 41 · stop hit 37 · liquidated 0 · other 4
  ZEC: 56 · stop hit 52 · liquidated 0 · other 4
  kPEPE: 51 · stop hit 47 · liquidated 0 · other 4
stop5m: 2809 losers of 3357 positions · stop hit 2802 (avg -1.00R) · liquidated 0 (avg n/a) · other 7 (time 7)
  BTC: 108 · stop hit 106 · liquidated 0 · other 2
  DOGE: 152 · stop hit 152 · liquidated 0 · other 0
  ENA: 212 · stop hit 212 · liquidated 0 · other 0
  ETH: 143 · stop hit 141 · liquidated 0 · other 2
  FARTCOIN: 149 · stop hit 148 · liquidated 0 · other 1
  HYPE: 192 · stop hit 192 · liquidated 0 · other 0
  NEAR: 193 · stop hit 193 · liquidated 0 · other 0
  ONDO: 233 · stop hit 233 · liquidated 0 · other 0
  PUMP: 174 · stop hit 174 · liquidated 0 · other 0
  SOL: 155 · stop hit 154 · liquidated 0 · other 1
  TRUMP: 155 · stop hit 155 · liquidated 0 · other 0
  WIF: 180 · stop hit 180 · liquidated 0 · other 0
  WLD: 211 · stop hit 210 · liquidated 0 · other 1
  XRP: 168 · stop hit 168 · liquidated 0 · other 0
  ZEC: 187 · stop hit 187 · liquidated 0 · other 0
  kPEPE: 197 · stop hit 197 · liquidated 0 · other 0
retest: 785 losers of 1234 positions · stop hit 694 (avg -0.97R) · liquidated 0 (avg n/a) · other 91 (end_of_data 2, time 89)
  BTC: 44 · stop hit 32 · liquidated 0 · other 12
  DOGE: 55 · stop hit 46 · liquidated 0 · other 9
  ENA: 51 · stop hit 47 · liquidated 0 · other 4
  ETH: 48 · stop hit 40 · liquidated 0 · other 8
  FARTCOIN: 50 · stop hit 47 · liquidated 0 · other 3
  HYPE: 59 · stop hit 55 · liquidated 0 · other 4
  NEAR: 49 · stop hit 40 · liquidated 0 · other 9
  ONDO: 46 · stop hit 43 · liquidated 0 · other 3
  PUMP: 42 · stop hit 41 · liquidated 0 · other 1
  SOL: 56 · stop hit 48 · liquidated 0 · other 8
  TRUMP: 46 · stop hit 40 · liquidated 0 · other 6
  WIF: 48 · stop hit 46 · liquidated 0 · other 2
  WLD: 50 · stop hit 45 · liquidated 0 · other 5
  XRP: 50 · stop hit 43 · liquidated 0 · other 7
  ZEC: 44 · stop hit 38 · liquidated 0 · other 6
  kPEPE: 47 · stop hit 43 · liquidated 0 · other 4
no_be: 876 losers of 1264 positions · stop hit 780 (avg -0.93R) · liquidated 0 (avg n/a) · other 96 (end_of_data 3, time 93)
  BTC: 44 · stop hit 35 · liquidated 0 · other 9
  DOGE: 56 · stop hit 45 · liquidated 0 · other 11
  ENA: 55 · stop hit 52 · liquidated 0 · other 3
  ETH: 44 · stop hit 37 · liquidated 0 · other 7
  FARTCOIN: 57 · stop hit 49 · liquidated 0 · other 8
  HYPE: 68 · stop hit 64 · liquidated 0 · other 4
  NEAR: 62 · stop hit 56 · liquidated 0 · other 6
  ONDO: 62 · stop hit 53 · liquidated 0 · other 9
  PUMP: 50 · stop hit 47 · liquidated 0 · other 3
  SOL: 57 · stop hit 48 · liquidated 0 · other 9
  TRUMP: 42 · stop hit 36 · liquidated 0 · other 6
  WIF: 59 · stop hit 56 · liquidated 0 · other 3
  WLD: 59 · stop hit 52 · liquidated 0 · other 7
  XRP: 48 · stop hit 44 · liquidated 0 · other 4
  ZEC: 55 · stop hit 51 · liquidated 0 · other 4
  kPEPE: 58 · stop hit 55 · liquidated 0 · other 3
quick: 934 losers of 1437 positions · stop hit 826 (avg -0.97R) · liquidated 0 (avg n/a) · other 108 (end_of_data 3, time 105)
  BTC: 48 · stop hit 36 · liquidated 0 · other 12
  DOGE: 57 · stop hit 44 · liquidated 0 · other 13
  ENA: 61 · stop hit 58 · liquidated 0 · other 3
  ETH: 48 · stop hit 40 · liquidated 0 · other 8
  FARTCOIN: 63 · stop hit 54 · liquidated 0 · other 9
  HYPE: 78 · stop hit 74 · liquidated 0 · other 4
  NEAR: 61 · stop hit 56 · liquidated 0 · other 5
  ONDO: 69 · stop hit 60 · liquidated 0 · other 9
  PUMP: 50 · stop hit 47 · liquidated 0 · other 3
  SOL: 60 · stop hit 50 · liquidated 0 · other 10
  TRUMP: 51 · stop hit 44 · liquidated 0 · other 7
  WIF: 60 · stop hit 56 · liquidated 0 · other 4
  WLD: 64 · stop hit 57 · liquidated 0 · other 7
  XRP: 53 · stop hit 47 · liquidated 0 · other 6
  ZEC: 55 · stop hit 51 · liquidated 0 · other 4
  kPEPE: 56 · stop hit 52 · liquidated 0 · other 4
ride: 858 losers of 1310 positions · stop hit 758 (avg -0.97R) · liquidated 0 (avg n/a) · other 100 (end_of_data 3, time 97)
  BTC: 43 · stop hit 32 · liquidated 0 · other 11
  DOGE: 55 · stop hit 44 · liquidated 0 · other 11
  ENA: 55 · stop hit 52 · liquidated 0 · other 3
  ETH: 44 · stop hit 36 · liquidated 0 · other 8
  FARTCOIN: 59 · stop hit 51 · liquidated 0 · other 8
  HYPE: 67 · stop hit 63 · liquidated 0 · other 4
  NEAR: 59 · stop hit 53 · liquidated 0 · other 6
  ONDO: 64 · stop hit 55 · liquidated 0 · other 9
  PUMP: 47 · stop hit 44 · liquidated 0 · other 3
  SOL: 56 · stop hit 47 · liquidated 0 · other 9
  TRUMP: 48 · stop hit 42 · liquidated 0 · other 6
  WIF: 56 · stop hit 52 · liquidated 0 · other 4
  WLD: 55 · stop hit 48 · liquidated 0 · other 7
  XRP: 46 · stop hit 42 · liquidated 0 · other 4
  ZEC: 52 · stop hit 48 · liquidated 0 · other 4
  kPEPE: 52 · stop hit 49 · liquidated 0 · other 3
fixed10: 526 losers of 800 positions · stop hit 470 (avg -0.97R) · liquidated 0 (avg n/a) · other 56 (end_of_data 2, time 54)
  BTC: 55 · stop hit 43 · liquidated 0 · other 12
  DOGE: 66 · stop hit 57 · liquidated 0 · other 9
  ENA: 13 · stop hit 13 · liquidated 0 · other 0
  ETH: 53 · stop hit 44 · liquidated 0 · other 9
  HYPE: 59 · stop hit 56 · liquidated 0 · other 3
  NEAR: 12 · stop hit 12 · liquidated 0 · other 0
  ONDO: 39 · stop hit 35 · liquidated 0 · other 4
  PUMP: 5 · stop hit 5 · liquidated 0 · other 0
  SOL: 60 · stop hit 51 · liquidated 0 · other 9
  TRUMP: 43 · stop hit 39 · liquidated 0 · other 4
  WLD: 25 · stop hit 25 · liquidated 0 · other 0
  XRP: 55 · stop hit 49 · liquidated 0 · other 6
  ZEC: 16 · stop hit 16 · liquidated 0 · other 0
  kPEPE: 25 · stop hit 25 · liquidated 0 · other 0
conviction: 707 losers of 1067 positions · stop hit 622 (avg -0.96R) · liquidated 0 (avg n/a) · other 85 (end_of_data 2, time 83)
  BTC: 46 · stop hit 35 · liquidated 0 · other 11
  DOGE: 43 · stop hit 36 · liquidated 0 · other 7
  ENA: 47 · stop hit 44 · liquidated 0 · other 3
  ETH: 34 · stop hit 25 · liquidated 0 · other 9
  FARTCOIN: 45 · stop hit 38 · liquidated 0 · other 7
  HYPE: 58 · stop hit 55 · liquidated 0 · other 3
  NEAR: 55 · stop hit 49 · liquidated 0 · other 6
  ONDO: 48 · stop hit 43 · liquidated 0 · other 5
  PUMP: 40 · stop hit 37 · liquidated 0 · other 3
  SOL: 43 · stop hit 39 · liquidated 0 · other 4
  TRUMP: 33 · stop hit 29 · liquidated 0 · other 4
  WIF: 38 · stop hit 36 · liquidated 0 · other 2
  WLD: 50 · stop hit 42 · liquidated 0 · other 8
  XRP: 39 · stop hit 35 · liquidated 0 · other 4
  ZEC: 48 · stop hit 43 · liquidated 0 · other 5
  kPEPE: 40 · stop hit 36 · liquidated 0 · other 4
scale: 825 losers of 1307 positions · stop hit 733 (avg -0.97R) · liquidated 0 (avg n/a) · other 92 (end_of_data 3, time 89)
  BTC: 45 · stop hit 35 · liquidated 0 · other 10
  DOGE: 50 · stop hit 41 · liquidated 0 · other 9
  ENA: 55 · stop hit 52 · liquidated 0 · other 3
  ETH: 43 · stop hit 37 · liquidated 0 · other 6
  FARTCOIN: 57 · stop hit 50 · liquidated 0 · other 7
  HYPE: 61 · stop hit 57 · liquidated 0 · other 4
  NEAR: 58 · stop hit 53 · liquidated 0 · other 5
  ONDO: 60 · stop hit 51 · liquidated 0 · other 9
  PUMP: 45 · stop hit 42 · liquidated 0 · other 3
  SOL: 55 · stop hit 46 · liquidated 0 · other 9
  TRUMP: 43 · stop hit 38 · liquidated 0 · other 5
  WIF: 53 · stop hit 49 · liquidated 0 · other 4
  WLD: 56 · stop hit 49 · liquidated 0 · other 7
  XRP: 43 · stop hit 39 · liquidated 0 · other 4
  ZEC: 50 · stop hit 46 · liquidated 0 · other 4
  kPEPE: 51 · stop hit 48 · liquidated 0 · other 3
flat_events: 859 losers of 1311 positions · stop hit 759 (avg -0.97R) · liquidated 0 (avg n/a) · other 100 (end_of_data 3, time 97)
  BTC: 43 · stop hit 32 · liquidated 0 · other 11
  DOGE: 55 · stop hit 44 · liquidated 0 · other 11
  ENA: 55 · stop hit 52 · liquidated 0 · other 3
  ETH: 44 · stop hit 36 · liquidated 0 · other 8
  FARTCOIN: 59 · stop hit 51 · liquidated 0 · other 8
  HYPE: 67 · stop hit 63 · liquidated 0 · other 4
  NEAR: 59 · stop hit 53 · liquidated 0 · other 6
  ONDO: 64 · stop hit 55 · liquidated 0 · other 9
  PUMP: 47 · stop hit 44 · liquidated 0 · other 3
  SOL: 56 · stop hit 47 · liquidated 0 · other 9
  TRUMP: 48 · stop hit 42 · liquidated 0 · other 6
  WIF: 56 · stop hit 52 · liquidated 0 · other 4
  WLD: 56 · stop hit 49 · liquidated 0 · other 7
  XRP: 46 · stop hit 42 · liquidated 0 · other 4
  ZEC: 52 · stop hit 48 · liquidated 0 · other 4
  kPEPE: 52 · stop hit 49 · liquidated 0 · other 3
night: 263 losers of 394 positions · stop hit 254 (avg -0.97R) · liquidated 0 (avg n/a) · other 9 (time 9)
  BTC: 10 · stop hit 10 · liquidated 0 · other 0
  DOGE: 15 · stop hit 15 · liquidated 0 · other 0
  ENA: 12 · stop hit 12 · liquidated 0 · other 0
  ETH: 20 · stop hit 19 · liquidated 0 · other 1
  FARTCOIN: 17 · stop hit 16 · liquidated 0 · other 1
  HYPE: 23 · stop hit 23 · liquidated 0 · other 0
  NEAR: 15 · stop hit 15 · liquidated 0 · other 0
  ONDO: 22 · stop hit 20 · liquidated 0 · other 2
  PUMP: 15 · stop hit 15 · liquidated 0 · other 0
  SOL: 15 · stop hit 14 · liquidated 0 · other 1
  TRUMP: 16 · stop hit 15 · liquidated 0 · other 1
  WIF: 16 · stop hit 15 · liquidated 0 · other 1
  WLD: 23 · stop hit 22 · liquidated 0 · other 1
  XRP: 16 · stop hit 15 · liquidated 0 · other 1
  ZEC: 13 · stop hit 13 · liquidated 0 · other 0
  kPEPE: 15 · stop hit 15 · liquidated 0 · other 0
```

## Filter attribution (shadow run)

| code | removed | removed losses | removed mean R | kept | kept mean R |
|---|---|---|---|---|---|
| extension | 2555 | 2222 | -0.74R | 105122 | -0.68R |
| event | 3568 | 3067 | -0.71R | 104109 | -0.68R |
| daily | 36200 | 31078 | -0.70R | 71477 | -0.66R |
| bias | 49008 | 40387 | -0.66R | 58669 | -0.69R |
| structure | 57810 | 47380 | -0.65R | 49867 | -0.71R |
| regime | 49167 | 40883 | -0.65R | 58510 | -0.70R |
| leader | 577 | 480 | -0.64R | 107100 | -0.68R |
| cascade | 2054 | 1516 | -0.42R | 105623 | -0.68R |
| chase | 663 | 460 | -0.35R | 107014 | -0.68R |

| book | refused | refused losses | refused mean R | kept | kept mean R |
|---|---|---|---|---|---|
| base | 101806 | 85692 | -0.67R | 5871 | -0.72R |
| loose | 97477 | 82034 | -0.67R | 10200 | -0.70R |
| score70 | 106347 | 89672 | -0.68R | 1330 | -0.73R |
| score80 | 107555 | 90719 | -0.68R | 122 | -0.75R |
| confirm | 103508 | 87188 | -0.68R | 4169 | -0.72R |
| stop5m | 93543 | 78446 | -0.67R | 14134 | -0.72R |
| retest | 101806 | 85692 | -0.67R | 5871 | -0.72R |
| no_be | 101806 | 85692 | -0.67R | 5871 | -0.72R |
| quick | 101806 | 85692 | -0.67R | 5871 | -0.72R |
| ride | 101806 | 85692 | -0.67R | 5871 | -0.72R |
| fixed10 | 104828 | 88285 | -0.68R | 2849 | -0.74R |
| conviction | 104090 | 87695 | -0.68R | 3587 | -0.71R |
| scale | 101806 | 85692 | -0.67R | 5871 | -0.72R |
| flat_events | 101806 | 85692 | -0.67R | 5871 | -0.72R |
| night | 106430 | 89770 | -0.68R | 1247 | -0.63R |

