# Perps backtest · paper only

Period: 2026-10-01 00:00 UTC to 2026-12-01 00:00 UTC (seam 2026-09-30 00:00 UTC) · venue binance · symbols BTC, ETH, SOL, DOGE, kPEPE, WIF, FARTCOIN, TRUMP · decisions on 5m bars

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

- Expectancy: **-0.20R** per position (95% interval -0.43R to +0.09R); -$2.35 per position
- Verdict: judged (279 positions, 205 losses, win rate 24%)
- Viable: no (gross -8.7 bps vs costs 17.0 bps per position)
- Concentration: WIF carries 100% of the positive net (concentrated)
- Net -$655.32; at 1.5x slippage -$757.02; at 2x -$858.72
- Max drawdown $863.06 (71.5%, equity); liquidations 0; fees $305.02; funding paid +$0.46
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, cascade 441

### loose

- Expectancy: **-0.19R** per position (95% interval -0.35R to +0.01R); -$1.62 per position
- Verdict: judged (574 positions, 399 losses, win rate 27%)
- Viable: no (gross -7.4 bps vs costs 17.0 bps per position)
- Concentration: BTC carries 100% of the positive net (concentrated)
- Net -$927.02; at 1.5x slippage -$1,131.10; at 2x -$1,335.17
- Max drawdown $1,057.01 (93.5%, equity); liquidations 0; fees $608.57; funding paid +$0.55
- Skips: bias 11013, not_ready 7998, room 5973, used 5520, score 1123, symbol_open 1112, event 1029, cascade 441
- Against base: base took 170 it refused (mean -0.16R); it took 465 base did not (mean -0.18R)

### score70

- Expectancy: **-0.13R** per position (95% interval -0.52R to +0.26R); -$2.09 per position
- Verdict: judged (110 positions, 82 losses, win rate 24%)
- Viable: no (gross -2.6 bps vs costs 17.1 bps per position)
- Concentration: WIF carries 89% of the positive net (concentrated)
- Net -$229.55; at 1.5x slippage -$270.86; at 2x -$312.16
- Max drawdown $408.09 (35.6%, equity); liquidations 0; fees $120.84; funding paid +$0.38
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, score 663
- Against base: base took 199 it refused (mean -0.24R); it took 30 base did not (mean -0.25R)

### score80

- Expectancy: **-0.17R** per position (95% interval -0.67R to +0.65R); -$3.21 per position
- Verdict: too early to tell (25 positions, 18 losses, win rate 28%)
- Viable: no (gross -4.7 bps vs costs 17.1 bps per position)
- Concentration: kPEPE carries 89% of the positive net (concentrated)
- Net -$80.15; at 1.5x slippage -$88.96; at 2x -$97.78
- Max drawdown $157.39 (14.7%, equity); liquidations 0; fees $25.57; funding paid +$0.10
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, score 857
- Against base: base took 265 it refused (mean -0.19R); it took 11 base did not (mean +0.04R)

### confirm

- Expectancy: **-0.24R** per position (95% interval -0.49R to +0.07R); -$2.73 per position
- Verdict: judged (228 positions, 172 losses, win rate 21%)
- Viable: no (gross -11.9 bps vs costs 17.0 bps per position)
- Concentration: WIF carries 100% of the positive net (concentrated)
- Net -$622.54; at 1.5x slippage -$707.27; at 2x -$792.00
- Max drawdown $777.99 (67.3%, equity); liquidations 0; fees $253.68; funding paid +$1.39
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, cascade 441
- Against base: base took 94 it refused (mean -0.25R); it took 43 base did not (mean -0.53R)

### stop5m

- Expectancy: **-0.26R** per position (95% interval -0.49R to +0.00R); -$2.30 per position
- Verdict: judged (336 positions, 250 losses, win rate 23%)
- Viable: no (gross -8.7 bps vs costs 17.0 bps per position)
- Concentration: WIF carries 100% of the positive net (concentrated)
- Net -$772.77; at 1.5x slippage -$901.10; at 2x -$1,029.42
- Max drawdown $848.44 (78.9%, equity); liquidations 0; fees $376.17; funding paid +$0.76
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1571, event 1029, symbol_open 497
- Against base (same entries): 221 shared, mean difference +0.05R (99.6% interval -0.05R to +0.14R)

### retest

- Expectancy: **-0.16R** per position (95% interval -0.41R to +0.14R); -$2.16 per position
- Verdict: judged (250 positions, 183 losses, win rate 24%)
- Viable: no (gross -7.7 bps vs costs 13.2 bps per position)
- Concentration: WIF carries 100% of the positive net (concentrated)
- Net -$540.61; at 1.5x slippage -$611.41; at 2x -$682.21
- Max drawdown $678.59 (59.6%, equity); liquidations 0; fees $216.99; funding paid -$0.12
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1030, cascade 441
- Against base (same entries): 209 shared, mean difference +0.19R (99.6% interval +0.08R to +0.34R)

### no_be

- Expectancy: **-0.20R** per position (95% interval -0.44R to +0.09R); -$2.42 per position
- Verdict: judged (277 positions, 210 losses, win rate 22%)
- Viable: no (gross -9.1 bps vs costs 17.0 bps per position)
- Concentration: WIF carries 100% of the positive net (concentrated)
- Net -$670.57; at 1.5x slippage -$771.88; at 2x -$873.18
- Max drawdown $878.31 (72.7%, equity); liquidations 0; fees $303.91; funding paid +$0.44
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, cascade 441
- Against base (same entries): 277 shared, mean difference -0.00R (99.6% interval -0.03R to +0.05R)

### quick

- Expectancy: **-0.23R** per position (95% interval -0.44R to +0.00R); -$2.52 per position
- Verdict: judged (293 positions, 216 losses, win rate 24%)
- Viable: no (gross -10.7 bps vs costs 17.1 bps per position)
- Concentration: none
- Net -$738.80; at 1.5x slippage -$840.78; at 2x -$942.76
- Max drawdown $951.23 (78.5%, equity); liquidations 0; fees $318.57; funding paid +$0.57
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, cascade 441
- Against base (same entries): 278 shared, mean difference -0.02R (99.6% interval -0.14R to +0.07R)

### ride

- Expectancy: **-0.18R** per position (95% interval -0.41R to +0.10R); -$2.12 per position
- Verdict: judged (279 positions, 205 losses, win rate 24%)
- Viable: no (gross -7.5 bps vs costs 17.0 bps per position)
- Concentration: WIF carries 100% of the positive net (concentrated)
- Net -$592.73; at 1.5x slippage -$694.99; at 2x -$797.25
- Max drawdown $800.47 (66.3%, equity); liquidations 0; fees $304.99; funding paid +$0.46
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, cascade 441
- Against base (same entries): 279 shared, mean difference +0.02R (99.6% interval +0.00R to +0.08R)

### fixed10

- Expectancy: **-0.28R** per position (95% interval -0.48R to -0.07R); -$1.80 per position
- Verdict: judged (241 positions, 181 losses, win rate 22%)
- Viable: no (gross -13.9 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$433.69; at 1.5x slippage -$494.25; at 2x -$554.82
- Max drawdown $552.19 (49.4%, equity); liquidations 0; fees $180.88; funding paid +$1.38
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, cascade 441
- Against base: base took 53 it refused (mean +0.09R); it took 15 base did not (mean -0.48R)

### conviction

- Expectancy: **-0.20R** per position (95% interval -0.51R to +0.14R); -$1.79 per position
- Verdict: judged (203 positions, 154 losses, win rate 22%)
- Viable: no (gross -6.7 bps vs costs 17.1 bps per position)
- Concentration: WIF carries 62% of the positive net (concentrated)
- Net -$363.17; at 1.5x slippage -$420.92; at 2x -$478.67
- Max drawdown $456.37 (41.7%, equity); liquidations 0; fees $169.62; funding paid +$0.73
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, cascade 441
- Against base: base took 108 it refused (mean -0.25R); it took 32 base did not (mean -0.42R)

### scale

- Expectancy: **-0.22R** per position (95% interval -0.40R to -0.02R); -$2.41 per position
- Verdict: judged (281 positions, 200 losses, win rate 27%)
- Viable: no (gross -10.1 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$676.33; at 1.5x slippage -$772.54; at 2x -$868.74
- Max drawdown $783.59 (70.8%, equity); liquidations 0; fees $303.41; funding paid +$0.41
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, symbol_open 444
- Against base (same entries): 275 shared, mean difference -0.02R (99.6% interval -0.16R to +0.08R)

### flat_events

- Expectancy: **-0.20R** per position (95% interval -0.43R to +0.09R); -$2.35 per position
- Verdict: judged (279 positions, 205 losses, win rate 24%)
- Viable: no (gross -8.7 bps vs costs 17.0 bps per position)
- Concentration: WIF carries 100% of the positive net (concentrated)
- Net -$655.32; at 1.5x slippage -$757.02; at 2x -$858.72
- Max drawdown $863.06 (71.5%, equity); liquidations 0; fees $305.02; funding paid +$0.46
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, cascade 441
- Against base (same entries): 279 shared, mean difference +0.00R (99.6% interval +0.00R to +0.00R)

### night

- Expectancy: **-0.44R** per position (95% interval -0.83R to +0.05R); -$5.08 per position
- Verdict: too early to tell (42 positions, 36 losses, win rate 14%)
- Viable: no (gross -23.9 bps vs costs 17.0 bps per position)
- Concentration: kPEPE carries 100% of the positive net (concentrated)
- Net -$213.53; at 1.5x slippage -$228.94; at 2x -$244.35
- Max drawdown $241.66 (23.5%, equity); liquidations 0; fees $47.35; funding paid +$0.02
- Skips: bias 11013, not_ready 7998, used 5520, regime 4608, structure 1972, room 1709, event 1029, hours 699
- Against base: base took 246 it refused (mean -0.14R); it took 9 base did not (mean +0.17R)

## How the losers ended

```
How the losers ended (positions closed at a loss)
base: 205 losers of 279 positions · stop hit 188 (avg -0.93R) · liquidated 0 (avg n/a) · other 17 (time 17)
  BTC: 34 · stop hit 29 · liquidated 0 · other 5
  DOGE: 33 · stop hit 30 · liquidated 0 · other 3
  ETH: 31 · stop hit 28 · liquidated 0 · other 3
  SOL: 36 · stop hit 34 · liquidated 0 · other 2
  WIF: 35 · stop hit 34 · liquidated 0 · other 1
  kPEPE: 36 · stop hit 33 · liquidated 0 · other 3
loose: 399 losers of 574 positions · stop hit 369 (avg -0.93R) · liquidated 0 (avg n/a) · other 30 (time 30)
  BTC: 42 · stop hit 31 · liquidated 0 · other 11
  DOGE: 80 · stop hit 75 · liquidated 0 · other 5
  ETH: 55 · stop hit 51 · liquidated 0 · other 4
  SOL: 78 · stop hit 76 · liquidated 0 · other 2
  WIF: 76 · stop hit 71 · liquidated 0 · other 5
  kPEPE: 68 · stop hit 65 · liquidated 0 · other 3
score70: 82 losers of 110 positions · stop hit 76 (avg -0.96R) · liquidated 0 (avg n/a) · other 6 (time 6)
  BTC: 13 · stop hit 12 · liquidated 0 · other 1
  DOGE: 20 · stop hit 17 · liquidated 0 · other 3
  ETH: 15 · stop hit 15 · liquidated 0 · other 0
  SOL: 15 · stop hit 14 · liquidated 0 · other 1
  WIF: 10 · stop hit 10 · liquidated 0 · other 0
  kPEPE: 9 · stop hit 8 · liquidated 0 · other 1
score80: 18 losers of 25 positions · stop hit 17 (avg -1.01R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 2 · stop hit 2 · liquidated 0 · other 0
  DOGE: 8 · stop hit 7 · liquidated 0 · other 1
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  SOL: 3 · stop hit 3 · liquidated 0 · other 0
  WIF: 1 · stop hit 1 · liquidated 0 · other 0
confirm: 172 losers of 228 positions · stop hit 160 (avg -0.92R) · liquidated 0 (avg n/a) · other 12 (time 12)
  BTC: 31 · stop hit 26 · liquidated 0 · other 5
  DOGE: 32 · stop hit 29 · liquidated 0 · other 3
  ETH: 26 · stop hit 26 · liquidated 0 · other 0
  SOL: 28 · stop hit 26 · liquidated 0 · other 2
  WIF: 25 · stop hit 25 · liquidated 0 · other 0
  kPEPE: 30 · stop hit 28 · liquidated 0 · other 2
stop5m: 250 losers of 336 positions · stop hit 233 (avg -0.93R) · liquidated 0 (avg n/a) · other 17 (time 17)
  BTC: 46 · stop hit 40 · liquidated 0 · other 6
  DOGE: 47 · stop hit 42 · liquidated 0 · other 5
  ETH: 43 · stop hit 42 · liquidated 0 · other 1
  SOL: 46 · stop hit 43 · liquidated 0 · other 3
  WIF: 33 · stop hit 32 · liquidated 0 · other 1
  kPEPE: 35 · stop hit 34 · liquidated 0 · other 1
retest: 183 losers of 250 positions · stop hit 169 (avg -0.94R) · liquidated 0 (avg n/a) · other 14 (time 14)
  BTC: 28 · stop hit 24 · liquidated 0 · other 4
  DOGE: 36 · stop hit 34 · liquidated 0 · other 2
  ETH: 27 · stop hit 26 · liquidated 0 · other 1
  SOL: 34 · stop hit 30 · liquidated 0 · other 4
  WIF: 28 · stop hit 27 · liquidated 0 · other 1
  kPEPE: 30 · stop hit 28 · liquidated 0 · other 2
no_be: 210 losers of 277 positions · stop hit 193 (avg -0.91R) · liquidated 0 (avg n/a) · other 17 (time 17)
  BTC: 34 · stop hit 29 · liquidated 0 · other 5
  DOGE: 34 · stop hit 31 · liquidated 0 · other 3
  ETH: 32 · stop hit 29 · liquidated 0 · other 3
  SOL: 37 · stop hit 35 · liquidated 0 · other 2
  WIF: 37 · stop hit 36 · liquidated 0 · other 1
  kPEPE: 36 · stop hit 33 · liquidated 0 · other 3
quick: 216 losers of 293 positions · stop hit 198 (avg -0.94R) · liquidated 0 (avg n/a) · other 18 (time 18)
  BTC: 34 · stop hit 28 · liquidated 0 · other 6
  DOGE: 34 · stop hit 31 · liquidated 0 · other 3
  ETH: 36 · stop hit 33 · liquidated 0 · other 3
  SOL: 37 · stop hit 35 · liquidated 0 · other 2
  WIF: 38 · stop hit 37 · liquidated 0 · other 1
  kPEPE: 37 · stop hit 34 · liquidated 0 · other 3
ride: 205 losers of 279 positions · stop hit 188 (avg -0.93R) · liquidated 0 (avg n/a) · other 17 (time 17)
  BTC: 34 · stop hit 29 · liquidated 0 · other 5
  DOGE: 33 · stop hit 30 · liquidated 0 · other 3
  ETH: 31 · stop hit 28 · liquidated 0 · other 3
  SOL: 36 · stop hit 34 · liquidated 0 · other 2
  WIF: 35 · stop hit 34 · liquidated 0 · other 1
  kPEPE: 36 · stop hit 33 · liquidated 0 · other 3
fixed10: 181 losers of 241 positions · stop hit 166 (avg -0.93R) · liquidated 0 (avg n/a) · other 15 (time 15)
  BTC: 36 · stop hit 31 · liquidated 0 · other 5
  DOGE: 36 · stop hit 33 · liquidated 0 · other 3
  ETH: 31 · stop hit 29 · liquidated 0 · other 2
  SOL: 41 · stop hit 39 · liquidated 0 · other 2
  kPEPE: 37 · stop hit 34 · liquidated 0 · other 3
conviction: 154 losers of 203 positions · stop hit 145 (avg -0.92R) · liquidated 0 (avg n/a) · other 9 (time 9)
  BTC: 29 · stop hit 26 · liquidated 0 · other 3
  DOGE: 33 · stop hit 30 · liquidated 0 · other 3
  ETH: 21 · stop hit 21 · liquidated 0 · other 0
  SOL: 27 · stop hit 25 · liquidated 0 · other 2
  WIF: 22 · stop hit 22 · liquidated 0 · other 0
  kPEPE: 22 · stop hit 21 · liquidated 0 · other 1
scale: 200 losers of 281 positions · stop hit 184 (avg -0.93R) · liquidated 0 (avg n/a) · other 16 (time 16)
  BTC: 35 · stop hit 30 · liquidated 0 · other 5
  DOGE: 34 · stop hit 31 · liquidated 0 · other 3
  ETH: 29 · stop hit 27 · liquidated 0 · other 2
  SOL: 36 · stop hit 34 · liquidated 0 · other 2
  WIF: 33 · stop hit 32 · liquidated 0 · other 1
  kPEPE: 33 · stop hit 30 · liquidated 0 · other 3
flat_events: 205 losers of 279 positions · stop hit 188 (avg -0.93R) · liquidated 0 (avg n/a) · other 17 (time 17)
  BTC: 34 · stop hit 29 · liquidated 0 · other 5
  DOGE: 33 · stop hit 30 · liquidated 0 · other 3
  ETH: 31 · stop hit 28 · liquidated 0 · other 3
  SOL: 36 · stop hit 34 · liquidated 0 · other 2
  WIF: 35 · stop hit 34 · liquidated 0 · other 1
  kPEPE: 36 · stop hit 33 · liquidated 0 · other 3
night: 36 losers of 42 positions · stop hit 31 (avg -0.97R) · liquidated 0 (avg n/a) · other 5 (time 5)
  BTC: 5 · stop hit 4 · liquidated 0 · other 1
  DOGE: 5 · stop hit 3 · liquidated 0 · other 2
  ETH: 3 · stop hit 3 · liquidated 0 · other 0
  SOL: 12 · stop hit 11 · liquidated 0 · other 1
  WIF: 6 · stop hit 6 · liquidated 0 · other 0
  kPEPE: 5 · stop hit 4 · liquidated 0 · other 1
```

## Filter attribution (shadow run)

| code | removed | removed losses | removed mean R | kept | kept mean R |
|---|---|---|---|---|---|
| extension | 787 | 581 | -0.37R | 26535 | -0.18R |
| daily | 8816 | 6395 | -0.30R | 18506 | -0.14R |
| event | 1155 | 840 | -0.24R | 26167 | -0.19R |
| bias | 14367 | 9823 | -0.22R | 12955 | -0.15R |
| structure | 12260 | 8112 | -0.20R | 15062 | -0.18R |
| cascade | 607 | 370 | -0.17R | 26715 | -0.19R |
| regime | 17023 | 11599 | -0.16R | 10299 | -0.24R |
| not_ready | 6097 | 4307 | -0.15R | 21225 | -0.20R |
| chase | 799 | 473 | -0.12R | 26523 | -0.19R |
| funding | 7 | 4 | -0.33R | 27315 | -0.19R |

| book | refused | refused losses | refused mean R | kept | kept mean R |
|---|---|---|---|---|---|
| base | 26548 | 18278 | -0.19R | 774 | -0.28R |
| loose | 25132 | 17326 | -0.20R | 2190 | -0.11R |
| score70 | 27091 | 18693 | -0.19R | 231 | -0.10R |
| score80 | 27284 | 18837 | -0.19R | 38 | -0.19R |
| confirm | 26771 | 18450 | -0.19R | 551 | -0.25R |
| stop5m | 26439 | 18211 | -0.19R | 883 | -0.27R |
| retest | 26548 | 18278 | -0.19R | 774 | -0.28R |
| no_be | 26548 | 18278 | -0.19R | 774 | -0.28R |
| quick | 26548 | 18278 | -0.19R | 774 | -0.28R |
| ride | 26548 | 18278 | -0.19R | 774 | -0.28R |
| fixed10 | 26697 | 18380 | -0.19R | 625 | -0.37R |
| conviction | 26822 | 18488 | -0.19R | 500 | -0.21R |
| scale | 26548 | 18278 | -0.19R | 774 | -0.28R |
| flat_events | 26548 | 18278 | -0.19R | 774 | -0.28R |
| night | 27226 | 18784 | -0.19R | 96 | -0.38R |

