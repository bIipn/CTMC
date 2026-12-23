# Perps backtest · paper only

Period: 2026-10-01 00:00 UTC to 2026-12-01 00:00 UTC (seam 2026-09-30 00:00 UTC) · venue binance · symbols BTC, ETH, SOL, DOGE, kPEPE, WIF, FARTCOIN, TRUMP · decisions on 1m bars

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

## Books

R per position after fees, slippage and funding comes first; dollars beside it. A book is judged only with at least 100 positions and 30 losses.

### base

- Expectancy: **-0.21R** per position (95% interval -0.34R to -0.07R); -$2.25 per position
- Verdict: judged (1714 positions, 1223 losses, win rate 26%)
- Viable: no (gross -10.1 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$3,856.83; at 1.5x slippage -$4,429.51; at 2x -$5,002.18
- Max drawdown $1,611.30 (65.5%, equity); liquidations 0; fees $1,884.28; funding paid +$10.40
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, symbol_open 4966, event 3854, cascade 1418

### loose

- Expectancy: **-0.19R** per position (95% interval -0.30R to -0.07R); -$1.78 per position
- Verdict: judged (2265 positions, 1582 losses, win rate 27%)
- Viable: no (gross -7.6 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$4,040.07; at 1.5x slippage -$4,804.84; at 2x -$5,569.62
- Max drawdown $1,460.92 (63.3%, equity); liquidations 0; fees $2,511.85; funding paid +$9.47
- Skips: bias 41503, room 24191, used 13335, symbol_open 8691, score 8032, event 3854, extension 1497, cascade 1418
- Against base: base took 1009 it refused (mean -0.24R); it took 1560 base did not (mean -0.20R)

### score70

- Expectancy: **-0.19R** per position (95% interval -0.43R to +0.07R); -$2.70 per position
- Verdict: judged (440 positions, 328 losses, win rate 23%)
- Viable: no (gross -7.5 bps vs costs 17.0 bps per position)
- Concentration: WIF carries 51% of the positive net
- Net -$1,186.78; at 1.5x slippage -$1,351.23; at 2x -$1,515.68
- Max drawdown $1,013.99 (54.6%, equity); liquidations 0; fees $507.97; funding paid +$0.86
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, score 6643, event 3854, cascade 1418
- Against base: base took 1542 it refused (mean -0.20R); it took 268 base did not (mean -0.10R)

### score80

- Expectancy: **-0.45R** per position (95% interval -0.86R to -0.13R); -$4.41 per position
- Verdict: too early to tell (48 positions, 39 losses, win rate 19%)
- Viable: no (gross -23.9 bps vs costs 17.1 bps per position)
- Concentration: WIF carries 81% of the positive net (concentrated)
- Net -$211.65; at 1.5x slippage -$228.90; at 2x -$246.15
- Max drawdown $200.56 (19.0%, equity); liquidations 0; fees $52.57; funding paid -$0.52
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, score 7705, event 3854, cascade 1418
- Against base: base took 1700 it refused (mean -0.21R); it took 34 base did not (mean -0.43R)

### confirm

- Expectancy: **-0.17R** per position (95% interval -0.32R to +0.00R); -$1.98 per position
- Verdict: judged (1398 positions, 999 losses, win rate 26%)
- Viable: no (gross -6.2 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$2,766.45; at 1.5x slippage -$3,242.35; at 2x -$3,718.25
- Max drawdown $1,212.45 (58.0%, equity); liquidations 0; fees $1,559.71; funding paid +$9.30
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, event 3854, symbol_open 3068, confirm 2347
- Against base: base took 666 it refused (mean -0.32R); it took 350 base did not (mean -0.26R)

### stop5m

- Expectancy: **-0.33R** per position (95% interval -0.46R to -0.18R); -$2.41 per position
- Verdict: judged (2679 positions, 2119 losses, win rate 19%)
- Viable: no (gross -7.8 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$6,463.56; at 1.5x slippage -$7,614.76; at 2x -$8,765.96
- Max drawdown $1,675.98 (65.5%, equity); liquidations 0; fees $3,524.55; funding paid +$12.66
- Skips: bias 41503, regime 13751, used 13335, structure 10916, symbol_open 7323, room 6842, event 3854, score 1565
- Against base (same entries): 1318 shared, mean difference -0.12R (99.6% interval -0.20R to -0.02R)

### retest

- Expectancy: **-0.21R** per position (95% interval -0.34R to -0.06R); -$2.03 per position
- Verdict: judged (1597 positions, 1128 losses, win rate 27%)
- Viable: no (gross -11.9 bps vs costs 12.7 bps per position)
- Concentration: none
- Net -$3,242.06; at 1.5x slippage -$3,631.28; at 2x -$4,020.51
- Max drawdown $1,115.59 (56.7%, equity); liquidations 0; fees $1,320.25; funding paid +$9.80
- Skips: bias 41503, regime 13751, used 13334, room 11481, structure 10916, symbol_open 4970, event 3858, cascade 1418
- Against base (same entries): 1362 shared, mean difference +0.13R (99.6% interval +0.10R to +0.18R)

### no_be

- Expectancy: **-0.21R** per position (95% interval -0.34R to -0.06R); -$2.18 per position
- Verdict: judged (1685 positions, 1230 losses, win rate 25%)
- Viable: no (gross -9.4 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$3,665.25; at 1.5x slippage -$4,227.13; at 2x -$4,789.00
- Max drawdown $1,683.36 (66.0%, equity); liquidations 0; fees $1,852.71; funding paid +$10.37
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, symbol_open 4989, event 3854, cascade 1418
- Against base (same entries): 1678 shared, mean difference +0.02R (99.6% interval -0.01R to +0.05R)

### quick

- Expectancy: **-0.21R** per position (95% interval -0.33R to -0.08R); -$2.15 per position
- Verdict: judged (1780 positions, 1252 losses, win rate 27%)
- Viable: no (gross -9.4 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$3,833.91; at 1.5x slippage -$4,405.76; at 2x -$4,977.61
- Max drawdown $1,460.84 (63.2%, equity); liquidations 0; fees $1,944.43; funding paid +$9.20
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, symbol_open 4898, event 3854, cascade 1418
- Against base (same entries): 1694 shared, mean difference -0.00R (99.6% interval -0.08R to +0.05R)

### ride

- Expectancy: **-0.21R** per position (95% interval -0.34R to -0.06R); -$2.20 per position
- Verdict: judged (1706 positions, 1219 losses, win rate 25%)
- Viable: no (gross -9.5 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$3,752.54; at 1.5x slippage -$4,324.14; at 2x -$4,895.74
- Max drawdown $1,711.48 (66.8%, equity); liquidations 0; fees $1,876.23; funding paid +$10.46
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, symbol_open 4974, event 3854, cascade 1418
- Against base (same entries): 1706 shared, mean difference +0.01R (99.6% interval -0.00R to +0.03R)

### fixed10

- Expectancy: **-0.25R** per position (95% interval -0.37R to -0.10R); -$2.10 per position
- Verdict: judged (1238 positions, 890 losses, win rate 24%)
- Viable: no (gross -11.0 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$2,604.28; at 1.5x slippage -$2,982.38; at 2x -$3,360.48
- Max drawdown $1,242.91 (59.3%, equity); liquidations 0; fees $1,237.68; funding paid +$9.88
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, event 3854, symbol_open 3618, leverage 1858
- Against base: base took 512 it refused (mean -0.15R); it took 36 base did not (mean -0.40R)

### conviction

- Expectancy: **-0.20R** per position (95% interval -0.35R to -0.01R); -$1.63 per position
- Verdict: judged (1117 positions, 814 losses, win rate 24%)
- Viable: no (gross -7.9 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$1,820.44; at 1.5x slippage -$2,122.16; at 2x -$2,423.89
- Max drawdown $1,086.02 (55.8%, equity); liquidations 0; fees $967.13; funding paid +$4.65
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, event 3854, band 3189, symbol_open 2529
- Against base: base took 995 it refused (mean -0.25R); it took 398 base did not (mean -0.23R)

### scale

- Expectancy: **-0.23R** per position (95% interval -0.34R to -0.12R); -$2.31 per position
- Verdict: judged (1717 positions, 1162 losses, win rate 31%)
- Viable: no (gross -11.6 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$3,967.80; at 1.5x slippage -$4,498.08; at 2x -$5,028.35
- Max drawdown $1,267.33 (60.1%, equity); liquidations 0; fees $1,829.65; funding paid +$9.05
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, symbol_open 4990, event 3854, cascade 1418
- Against base (same entries): 1694 shared, mean difference -0.01R (99.6% interval -0.07R to +0.03R)

### flat_events

- Expectancy: **-0.21R** per position (95% interval -0.34R to -0.07R); -$2.25 per position
- Verdict: judged (1714 positions, 1223 losses, win rate 26%)
- Viable: no (gross -10.1 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$3,856.83; at 1.5x slippage -$4,429.51; at 2x -$5,002.18
- Max drawdown $1,611.30 (65.5%, equity); liquidations 0; fees $1,884.28; funding paid +$10.40
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, symbol_open 4966, event 3854, cascade 1418
- Against base (same entries): 1714 shared, mean difference +0.00R (99.6% interval +0.00R to +0.00R)

### night

- Expectancy: **-0.24R** per position (95% interval -0.42R to -0.02R); -$1.96 per position
- Verdict: judged (314 positions, 228 losses, win rate 24%)
- Viable: no (gross -7.7 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$615.99; at 1.5x slippage -$723.14; at 2x -$830.29
- Max drawdown $548.89 (28.4%, equity); liquidations 0; fees $362.27; funding paid +$2.05
- Skips: bias 41503, regime 13751, used 13335, room 11481, structure 10916, hours 5911, event 3854, cascade 1418
- Against base: base took 1460 it refused (mean -0.20R); it took 60 base did not (mean +0.12R)

## How the losers ended

```
How the losers ended (positions closed at a loss)
base: 1223 losers of 1714 positions · stop hit 972 (avg -0.94R) · liquidated 0 (avg n/a) · other 251 (end_of_data 2, time 249)
  BTC: 115 · stop hit 70 · liquidated 0 · other 45
  DOGE: 161 · stop hit 127 · liquidated 0 · other 34
  ETH: 131 · stop hit 92 · liquidated 0 · other 39
  FARTCOIN: 160 · stop hit 139 · liquidated 0 · other 21
  SOL: 162 · stop hit 124 · liquidated 0 · other 38
  TRUMP: 155 · stop hit 137 · liquidated 0 · other 18
  WIF: 155 · stop hit 126 · liquidated 0 · other 29
  kPEPE: 184 · stop hit 157 · liquidated 0 · other 27
loose: 1582 losers of 2265 positions · stop hit 1256 (avg -0.95R) · liquidated 0 (avg n/a) · other 326 (time 326)
  BTC: 140 · stop hit 74 · liquidated 0 · other 66
  DOGE: 204 · stop hit 157 · liquidated 0 · other 47
  ETH: 153 · stop hit 102 · liquidated 0 · other 51
  FARTCOIN: 224 · stop hit 189 · liquidated 0 · other 35
  SOL: 211 · stop hit 157 · liquidated 0 · other 54
  TRUMP: 203 · stop hit 176 · liquidated 0 · other 27
  WIF: 206 · stop hit 184 · liquidated 0 · other 22
  kPEPE: 241 · stop hit 217 · liquidated 0 · other 24
score70: 328 losers of 440 positions · stop hit 287 (avg -0.94R) · liquidated 0 (avg n/a) · other 41 (time 41)
  BTC: 47 · stop hit 37 · liquidated 0 · other 10
  DOGE: 40 · stop hit 35 · liquidated 0 · other 5
  ETH: 43 · stop hit 40 · liquidated 0 · other 3
  FARTCOIN: 36 · stop hit 35 · liquidated 0 · other 1
  SOL: 57 · stop hit 46 · liquidated 0 · other 11
  TRUMP: 38 · stop hit 34 · liquidated 0 · other 4
  WIF: 36 · stop hit 31 · liquidated 0 · other 5
  kPEPE: 31 · stop hit 29 · liquidated 0 · other 2
score80: 39 losers of 48 positions · stop hit 36 (avg -0.99R) · liquidated 0 (avg n/a) · other 3 (time 3)
  BTC: 8 · stop hit 6 · liquidated 0 · other 2
  DOGE: 5 · stop hit 5 · liquidated 0 · other 0
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  FARTCOIN: 6 · stop hit 6 · liquidated 0 · other 0
  SOL: 6 · stop hit 6 · liquidated 0 · other 0
  TRUMP: 3 · stop hit 3 · liquidated 0 · other 0
  WIF: 4 · stop hit 3 · liquidated 0 · other 1
  kPEPE: 4 · stop hit 4 · liquidated 0 · other 0
confirm: 999 losers of 1398 positions · stop hit 791 (avg -0.95R) · liquidated 0 (avg n/a) · other 208 (time 208)
  BTC: 102 · stop hit 60 · liquidated 0 · other 42
  DOGE: 134 · stop hit 104 · liquidated 0 · other 30
  ETH: 113 · stop hit 85 · liquidated 0 · other 28
  FARTCOIN: 118 · stop hit 105 · liquidated 0 · other 13
  SOL: 133 · stop hit 101 · liquidated 0 · other 32
  TRUMP: 135 · stop hit 120 · liquidated 0 · other 15
  WIF: 123 · stop hit 99 · liquidated 0 · other 24
  kPEPE: 141 · stop hit 117 · liquidated 0 · other 24
stop5m: 2119 losers of 2679 positions · stop hit 1989 (avg -0.99R) · liquidated 0 (avg n/a) · other 130 (end_of_data 1, time 129)
  BTC: 217 · stop hit 174 · liquidated 0 · other 43
  DOGE: 261 · stop hit 243 · liquidated 0 · other 18
  ETH: 262 · stop hit 241 · liquidated 0 · other 21
  FARTCOIN: 288 · stop hit 281 · liquidated 0 · other 7
  SOL: 272 · stop hit 252 · liquidated 0 · other 20
  TRUMP: 251 · stop hit 240 · liquidated 0 · other 11
  WIF: 279 · stop hit 277 · liquidated 0 · other 2
  kPEPE: 289 · stop hit 281 · liquidated 0 · other 8
retest: 1128 losers of 1597 positions · stop hit 908 (avg -0.95R) · liquidated 0 (avg n/a) · other 220 (end_of_data 2, time 218)
  BTC: 102 · stop hit 62 · liquidated 0 · other 40
  DOGE: 156 · stop hit 121 · liquidated 0 · other 35
  ETH: 117 · stop hit 84 · liquidated 0 · other 33
  FARTCOIN: 142 · stop hit 126 · liquidated 0 · other 16
  SOL: 139 · stop hit 113 · liquidated 0 · other 26
  TRUMP: 148 · stop hit 130 · liquidated 0 · other 18
  WIF: 153 · stop hit 126 · liquidated 0 · other 27
  kPEPE: 171 · stop hit 146 · liquidated 0 · other 25
no_be: 1230 losers of 1685 positions · stop hit 985 (avg -0.93R) · liquidated 0 (avg n/a) · other 245 (end_of_data 2, time 243)
  BTC: 113 · stop hit 69 · liquidated 0 · other 44
  DOGE: 164 · stop hit 131 · liquidated 0 · other 33
  ETH: 135 · stop hit 96 · liquidated 0 · other 39
  FARTCOIN: 161 · stop hit 140 · liquidated 0 · other 21
  SOL: 164 · stop hit 126 · liquidated 0 · other 38
  TRUMP: 156 · stop hit 138 · liquidated 0 · other 18
  WIF: 155 · stop hit 128 · liquidated 0 · other 27
  kPEPE: 182 · stop hit 157 · liquidated 0 · other 25
quick: 1252 losers of 1780 positions · stop hit 989 (avg -0.95R) · liquidated 0 (avg n/a) · other 263 (end_of_data 2, time 261)
  BTC: 118 · stop hit 73 · liquidated 0 · other 45
  DOGE: 161 · stop hit 125 · liquidated 0 · other 36
  ETH: 131 · stop hit 90 · liquidated 0 · other 41
  FARTCOIN: 168 · stop hit 145 · liquidated 0 · other 23
  SOL: 162 · stop hit 122 · liquidated 0 · other 40
  TRUMP: 161 · stop hit 142 · liquidated 0 · other 19
  WIF: 163 · stop hit 133 · liquidated 0 · other 30
  kPEPE: 188 · stop hit 159 · liquidated 0 · other 29
ride: 1219 losers of 1706 positions · stop hit 969 (avg -0.94R) · liquidated 0 (avg n/a) · other 250 (end_of_data 2, time 248)
  BTC: 115 · stop hit 70 · liquidated 0 · other 45
  DOGE: 161 · stop hit 127 · liquidated 0 · other 34
  ETH: 131 · stop hit 92 · liquidated 0 · other 39
  FARTCOIN: 159 · stop hit 138 · liquidated 0 · other 21
  SOL: 161 · stop hit 123 · liquidated 0 · other 38
  TRUMP: 154 · stop hit 136 · liquidated 0 · other 18
  WIF: 155 · stop hit 126 · liquidated 0 · other 29
  kPEPE: 183 · stop hit 157 · liquidated 0 · other 26
fixed10: 890 losers of 1238 positions · stop hit 688 (avg -0.93R) · liquidated 0 (avg n/a) · other 202 (end_of_data 2, time 200)
  BTC: 116 · stop hit 70 · liquidated 0 · other 46
  DOGE: 162 · stop hit 127 · liquidated 0 · other 35
  ETH: 127 · stop hit 89 · liquidated 0 · other 38
  SOL: 162 · stop hit 123 · liquidated 0 · other 39
  TRUMP: 149 · stop hit 131 · liquidated 0 · other 18
  kPEPE: 174 · stop hit 148 · liquidated 0 · other 26
conviction: 814 losers of 1117 positions · stop hit 663 (avg -0.93R) · liquidated 0 (avg n/a) · other 151 (time 151)
  BTC: 81 · stop hit 51 · liquidated 0 · other 30
  DOGE: 113 · stop hit 90 · liquidated 0 · other 23
  ETH: 80 · stop hit 60 · liquidated 0 · other 20
  FARTCOIN: 107 · stop hit 95 · liquidated 0 · other 12
  SOL: 124 · stop hit 100 · liquidated 0 · other 24
  TRUMP: 111 · stop hit 103 · liquidated 0 · other 8
  WIF: 100 · stop hit 84 · liquidated 0 · other 16
  kPEPE: 98 · stop hit 80 · liquidated 0 · other 18
scale: 1162 losers of 1717 positions · stop hit 922 (avg -0.96R) · liquidated 0 (avg n/a) · other 240 (end_of_data 2, time 238)
  BTC: 111 · stop hit 65 · liquidated 0 · other 46
  DOGE: 153 · stop hit 119 · liquidated 0 · other 34
  ETH: 123 · stop hit 86 · liquidated 0 · other 37
  FARTCOIN: 153 · stop hit 133 · liquidated 0 · other 20
  SOL: 153 · stop hit 116 · liquidated 0 · other 37
  TRUMP: 145 · stop hit 130 · liquidated 0 · other 15
  WIF: 151 · stop hit 125 · liquidated 0 · other 26
  kPEPE: 173 · stop hit 148 · liquidated 0 · other 25
flat_events: 1223 losers of 1714 positions · stop hit 972 (avg -0.94R) · liquidated 0 (avg n/a) · other 251 (end_of_data 2, time 249)
  BTC: 115 · stop hit 70 · liquidated 0 · other 45
  DOGE: 161 · stop hit 127 · liquidated 0 · other 34
  ETH: 131 · stop hit 92 · liquidated 0 · other 39
  FARTCOIN: 160 · stop hit 139 · liquidated 0 · other 21
  SOL: 162 · stop hit 124 · liquidated 0 · other 38
  TRUMP: 155 · stop hit 137 · liquidated 0 · other 18
  WIF: 155 · stop hit 126 · liquidated 0 · other 29
  kPEPE: 184 · stop hit 157 · liquidated 0 · other 27
night: 228 losers of 314 positions · stop hit 170 (avg -0.95R) · liquidated 0 (avg n/a) · other 58 (time 58)
  BTC: 19 · stop hit 12 · liquidated 0 · other 7
  DOGE: 28 · stop hit 24 · liquidated 0 · other 4
  ETH: 23 · stop hit 13 · liquidated 0 · other 10
  FARTCOIN: 33 · stop hit 24 · liquidated 0 · other 9
  SOL: 31 · stop hit 20 · liquidated 0 · other 11
  TRUMP: 32 · stop hit 25 · liquidated 0 · other 7
  WIF: 29 · stop hit 25 · liquidated 0 · other 4
  kPEPE: 33 · stop hit 27 · liquidated 0 · other 6
```

## Filter attribution (shadow run)

| code | removed | removed losses | removed mean R | kept | kept mean R |
|---|---|---|---|---|---|
| extension | 1878 | 1413 | -0.37R | 88712 | -0.19R |
| daily | 30234 | 21022 | -0.27R | 60356 | -0.15R |
| event | 3433 | 2398 | -0.22R | 87157 | -0.19R |
| bias | 43028 | 28186 | -0.18R | 47562 | -0.19R |
| leader | 711 | 477 | -0.18R | 89879 | -0.19R |
| structure | 49060 | 32231 | -0.18R | 41530 | -0.21R |
| regime | 40428 | 27387 | -0.17R | 50162 | -0.20R |
| cascade | 1493 | 957 | -0.06R | 89097 | -0.19R |
| chase | 501 | 276 | +0.08R | 90089 | -0.19R |
| funding | 37 | 23 | -0.26R | 90553 | -0.19R |

| book | refused | refused losses | refused mean R | kept | kept mean R |
|---|---|---|---|---|---|
| base | 83734 | 56850 | -0.19R | 6856 | -0.18R |
| loose | 79309 | 53738 | -0.19R | 11281 | -0.16R |
| score70 | 89443 | 60852 | -0.19R | 1147 | -0.19R |
| score80 | 90493 | 61630 | -0.19R | 97 | -0.39R |
| confirm | 86029 | 58461 | -0.19R | 4561 | -0.13R |
| stop5m | 79905 | 54088 | -0.19R | 10685 | -0.21R |
| retest | 83734 | 56850 | -0.19R | 6856 | -0.18R |
| no_be | 83734 | 56850 | -0.19R | 6856 | -0.18R |
| quick | 83734 | 56850 | -0.19R | 6856 | -0.18R |
| ride | 83734 | 56850 | -0.19R | 6856 | -0.18R |
| fixed10 | 85660 | 58203 | -0.19R | 4930 | -0.22R |
| conviction | 86889 | 59018 | -0.19R | 3701 | -0.14R |
| scale | 83734 | 56850 | -0.19R | 6856 | -0.18R |
| flat_events | 83734 | 56850 | -0.19R | 6856 | -0.18R |
| night | 89546 | 60941 | -0.19R | 1044 | -0.27R |

