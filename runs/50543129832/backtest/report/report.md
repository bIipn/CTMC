# Perps backtest · paper only

Period: 2025-06-01 00:00 UTC to 2026-06-01 00:00 UTC (seam 2025-05-31 00:00 UTC) · venue binance · symbols BTC, ETH, SOL · decisions on 5m bars

events: fixed windows (entries only), event exits off: no calendar

Inputs the backtest lacks compared with live: news, order book, liquidations, polymarket.

- BTC: 527040 1m bars, 0 empty minutes confirmed, 0 gap minutes
- ETH: 527040 1m bars, 0 empty minutes confirmed, 0 gap minutes
- SOL: 527040 1m bars, 0 empty minutes confirmed, 0 gap minutes

## Books

R per position after fees, slippage and funding comes first; dollars beside it. A book is judged only with at least 100 positions and 30 losses.

### base

- Expectancy: **-0.33R** per position (95% interval -0.72R to +0.21R); -$4.18 per position
- Verdict: too early to tell (76 positions, 55 losses, win rate 20%)
- Viable: no (gross -8.4 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$317.85; at 1.5x slippage -$357.70; at 2x -$397.55
- Max drawdown $394.80 (38.9%, equity); liquidations 0; fees $115.95; funding paid +$1.33
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094

### loose

- Expectancy: **-0.26R** per position (95% interval -0.42R to -0.09R); -$3.10 per position
- Verdict: judged (294 positions, 206 losses, win rate 26%)
- Viable: no (gross -12.1 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$910.87; at 1.5x slippage -$1,065.57; at 2x -$1,220.27
- Max drawdown $929.72 (91.3%, equity); liquidations 0; fees $456.91; funding paid +$6.14
- Skips: bias 48396, used 15131, room 10674, event 3368, extension 3106, cascade 1094, symbol_open 584, chase 583
- Against base: base took 61 it refused (mean -0.27R); it took 279 base did not (mean -0.24R)

### score70

- Expectancy: **-0.24R** per position (95% interval -0.85R to +0.79R); -$3.24 per position
- Verdict: too early to tell (35 positions, 26 losses, win rate 19%)
- Viable: no (gross 13.7 bps vs costs 17.0 bps per position)
- Concentration: SOL carries 100% of the positive net (concentrated)
- Net -$113.48; at 1.5x slippage -$130.03; at 2x -$146.58
- Max drawdown $227.52 (22.7%, equity); liquidations 0; fees $47.45; funding paid +$1.00
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 42 it refused (mean -0.41R); it took 1 base did not (mean -0.50R)

### score80

- Expectancy: **-0.43R** per position (interval n/a (under 10 positions with an R, or one day)); -$6.13 per position
- Verdict: too early to tell (2 positions, 1 losses, win rate 50%)
- Viable: no (gross -20.2 bps vs costs 17.1 bps per position)
- Concentration: BTC carries 100% of the positive net (concentrated)
- Net -$12.26; at 1.5x slippage -$13.66; at 2x -$15.06
- Max drawdown $22.39 (2.2%, equity); liquidations 0; fees $4.00; funding paid +$0.17
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 74 it refused (mean -0.33R); it took 0 base did not (mean n/a)

### confirm

- Expectancy: **-0.33R** per position (95% interval -0.77R to +0.38R); -$4.11 per position
- Verdict: too early to tell (58 positions, 42 losses, win rate 22%)
- Viable: no (gross -3.6 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$238.63; at 1.5x slippage -$269.08; at 2x -$299.53
- Max drawdown $345.17 (34.4%, equity); liquidations 0; fees $86.96; funding paid +$1.21
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 18 it refused (mean -0.34R); it took 0 base did not (mean n/a)

### stop5m

- Expectancy: **-0.42R** per position (95% interval -0.64R to -0.14R); -$4.18 per position
- Verdict: judged (110 positions, 83 losses, win rate 22%)
- Viable: no (gross -11.5 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$459.40; at 1.5x slippage -$522.78; at 2x -$586.15
- Max drawdown $468.40 (46.5%, equity); liquidations 0; fees $182.93; funding paid +$0.84
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 61 shared, mean difference -0.08R (99.6% interval -0.44R to +0.15R)

### retest

- Expectancy: **-0.44R** per position (95% interval -0.69R to -0.15R); -$5.15 per position
- Verdict: too early to tell (67 positions, 50 losses, win rate 22%)
- Viable: no (gross -31.9 bps vs costs 13.7 bps per position)
- Concentration: none
- Net -$344.97; at 1.5x slippage -$374.47; at 2x -$403.97
- Max drawdown $441.60 (40.4%, equity); liquidations 0; fees $85.36; funding paid +$0.75
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 63 shared, mean difference +0.19R (99.6% interval +0.02R to +0.50R)

### no_be

- Expectancy: **-0.37R** per position (95% interval -0.75R to +0.19R); -$4.68 per position
- Verdict: too early to tell (75 positions, 59 losses, win rate 18%)
- Viable: no (gross -11.0 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$350.64; at 1.5x slippage -$390.14; at 2x -$429.64
- Max drawdown $404.50 (39.9%, equity); liquidations 0; fees $114.95; funding paid +$1.33
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 75 shared, mean difference -0.05R (99.6% interval -0.11R to +0.00R)

### quick

- Expectancy: **-0.38R** per position (95% interval -0.68R to -0.06R); -$4.49 per position
- Verdict: too early to tell (76 positions, 55 losses, win rate 20%)
- Viable: no (gross -21.2 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$341.20; at 1.5x slippage -$379.32; at 2x -$417.45
- Max drawdown $369.31 (36.4%, equity); liquidations 0; fees $115.98; funding paid +$1.01
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 76 shared, mean difference -0.05R (99.6% interval -0.53R to +0.17R)

### ride

- Expectancy: **-0.33R** per position (95% interval -0.72R to +0.21R); -$4.18 per position
- Verdict: too early to tell (76 positions, 55 losses, win rate 20%)
- Viable: no (gross -8.4 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$317.85; at 1.5x slippage -$357.70; at 2x -$397.55
- Max drawdown $394.80 (38.9%, equity); liquidations 0; fees $115.95; funding paid +$1.33
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 76 shared, mean difference +0.00R (99.6% interval +0.00R to +0.00R)

### fixed10

- Expectancy: **-0.45R** per position (95% interval -0.70R to -0.15R); -$3.24 per position
- Verdict: too early to tell (70 positions, 50 losses, win rate 21%)
- Viable: no (gross -22.2 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$226.53; at 1.5x slippage -$250.73; at 2x -$274.93
- Max drawdown $255.02 (25.3%, equity); liquidations 0; fees $69.99; funding paid +$0.96
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 6 it refused (mean +1.07R); it took 0 base did not (mean n/a)

### conviction

- Expectancy: **-0.33R** per position (95% interval -0.72R to +0.22R); -$3.02 per position
- Verdict: too early to tell (75 positions, 54 losses, win rate 21%)
- Viable: no (gross -7.2 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$226.35; at 1.5x slippage -$255.55; at 2x -$284.75
- Max drawdown $310.92 (30.9%, equity); liquidations 0; fees $84.45; funding paid +$1.22
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 1 it refused (mean -0.51R); it took 0 base did not (mean n/a)

### scale

- Expectancy: **-0.37R** per position (95% interval -0.68R to -0.00R); -$4.63 per position
- Verdict: too early to tell (76 positions, 57 losses, win rate 22%)
- Viable: no (gross -17.6 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$351.77; at 1.5x slippage -$389.69; at 2x -$427.60
- Max drawdown $372.17 (36.7%, equity); liquidations 0; fees $113.68; funding paid +$1.02
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 76 shared, mean difference -0.04R (99.6% interval -0.35R to +0.12R)

### flat_events

- Expectancy: **-0.33R** per position (95% interval -0.72R to +0.21R); -$4.18 per position
- Verdict: too early to tell (76 positions, 55 losses, win rate 20%)
- Viable: no (gross -8.4 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$317.85; at 1.5x slippage -$357.70; at 2x -$397.55
- Max drawdown $394.80 (38.9%, equity); liquidations 0; fees $115.95; funding paid +$1.33
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 76 shared, mean difference +0.00R (99.6% interval +0.00R to +0.00R)

### night

- Expectancy: **-0.66R** per position (95% interval -0.88R to -0.39R); -$7.80 per position
- Verdict: too early to tell (15 positions, 10 losses, win rate 17%)
- Viable: no (gross -44.6 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$116.93; at 1.5x slippage -$125.38; at 2x -$133.83
- Max drawdown $135.87 (13.4%, equity); liquidations 0; fees $25.03; funding paid +$0.00
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 61 it refused (mean -0.25R); it took 0 base did not (mean n/a)

## How the losers ended

```
How the losers ended (positions closed at a loss)
base: 55 losers of 76 positions · stop hit 52 (avg -0.99R) · liquidated 0 (avg n/a) · other 3 (time 3)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  ETH: 18 · stop hit 17 · liquidated 0 · other 1
  SOL: 21 · stop hit 19 · liquidated 0 · other 2
loose: 206 losers of 294 positions · stop hit 194 (avg -0.93R) · liquidated 0 (avg n/a) · other 12 (time 12)
  BTC: 47 · stop hit 36 · liquidated 0 · other 11
  ETH: 76 · stop hit 76 · liquidated 0 · other 0
  SOL: 83 · stop hit 82 · liquidated 0 · other 1
score70: 26 losers of 35 positions · stop hit 25 (avg -0.99R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 7 · stop hit 7 · liquidated 0 · other 0
  ETH: 12 · stop hit 11 · liquidated 0 · other 1
  SOL: 7 · stop hit 7 · liquidated 0 · other 0
score80: 1 losers of 2 positions · stop hit 1 (avg -1.00R) · liquidated 0 (avg n/a) · other 0
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
confirm: 42 losers of 58 positions · stop hit 42 (avg -0.98R) · liquidated 0 (avg n/a) · other 0
  BTC: 13 · stop hit 13 · liquidated 0 · other 0
  ETH: 13 · stop hit 13 · liquidated 0 · other 0
  SOL: 16 · stop hit 16 · liquidated 0 · other 0
stop5m: 83 losers of 110 positions · stop hit 82 (avg -0.94R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 27 · stop hit 27 · liquidated 0 · other 0
  ETH: 26 · stop hit 25 · liquidated 0 · other 1
  SOL: 30 · stop hit 30 · liquidated 0 · other 0
retest: 50 losers of 67 positions · stop hit 46 (avg -0.99R) · liquidated 0 (avg n/a) · other 4 (time 4)
  BTC: 15 · stop hit 14 · liquidated 0 · other 1
  ETH: 18 · stop hit 17 · liquidated 0 · other 1
  SOL: 17 · stop hit 15 · liquidated 0 · other 2
no_be: 59 losers of 75 positions · stop hit 56 (avg -0.96R) · liquidated 0 (avg n/a) · other 3 (time 3)
  BTC: 17 · stop hit 17 · liquidated 0 · other 0
  ETH: 21 · stop hit 20 · liquidated 0 · other 1
  SOL: 21 · stop hit 19 · liquidated 0 · other 2
quick: 55 losers of 76 positions · stop hit 52 (avg -0.99R) · liquidated 0 (avg n/a) · other 3 (time 3)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  ETH: 18 · stop hit 17 · liquidated 0 · other 1
  SOL: 21 · stop hit 19 · liquidated 0 · other 2
ride: 55 losers of 76 positions · stop hit 52 (avg -0.99R) · liquidated 0 (avg n/a) · other 3 (time 3)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  ETH: 18 · stop hit 17 · liquidated 0 · other 1
  SOL: 21 · stop hit 19 · liquidated 0 · other 2
fixed10: 50 losers of 70 positions · stop hit 49 (avg -0.99R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  ETH: 15 · stop hit 15 · liquidated 0 · other 0
  SOL: 19 · stop hit 18 · liquidated 0 · other 1
conviction: 54 losers of 75 positions · stop hit 52 (avg -0.99R) · liquidated 0 (avg n/a) · other 2 (time 2)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  ETH: 18 · stop hit 17 · liquidated 0 · other 1
  SOL: 20 · stop hit 19 · liquidated 0 · other 1
scale: 57 losers of 76 positions · stop hit 54 (avg -0.97R) · liquidated 0 (avg n/a) · other 3 (time 3)
  BTC: 17 · stop hit 17 · liquidated 0 · other 0
  ETH: 19 · stop hit 18 · liquidated 0 · other 1
  SOL: 21 · stop hit 19 · liquidated 0 · other 2
flat_events: 55 losers of 76 positions · stop hit 52 (avg -0.99R) · liquidated 0 (avg n/a) · other 3 (time 3)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  ETH: 18 · stop hit 17 · liquidated 0 · other 1
  SOL: 21 · stop hit 19 · liquidated 0 · other 2
night: 10 losers of 15 positions · stop hit 10 (avg -1.01R) · liquidated 0 (avg n/a) · other 0
  BTC: 3 · stop hit 3 · liquidated 0 · other 0
  ETH: 4 · stop hit 4 · liquidated 0 · other 0
  SOL: 3 · stop hit 3 · liquidated 0 · other 0
```

## Filter attribution (shadow run)

| code | removed | removed losses | removed mean R | kept | kept mean R |
|---|---|---|---|---|---|
| event | 2842 | 2064 | -0.33R | 63802 | -0.22R |
| daily | 20253 | 13901 | -0.24R | 46391 | -0.22R |
| structure | 29951 | 20046 | -0.24R | 36693 | -0.22R |
| regime | 48235 | 32789 | -0.23R | 18409 | -0.21R |
| bias | 49600 | 33580 | -0.22R | 17044 | -0.23R |
| extension | 7132 | 4986 | -0.21R | 59512 | -0.23R |
| chase | 5096 | 3289 | -0.13R | 61548 | -0.23R |
| cascade | 1137 | 665 | -0.01R | 65507 | -0.23R |
| funding | 66 | 42 | -0.25R | 66578 | -0.23R |

| book | refused | refused losses | refused mean R | kept | kept mean R |
|---|---|---|---|---|---|
| base | 66555 | 45265 | -0.23R | 89 | -0.35R |
| loose | 64979 | 44123 | -0.22R | 1665 | -0.28R |
| score70 | 66610 | 45305 | -0.23R | 34 | -0.17R |
| score80 | 66642 | 45328 | -0.23R | 2 | -0.43R |
| confirm | 66578 | 45283 | -0.23R | 66 | -0.31R |
| stop5m | 66501 | 45232 | -0.23R | 143 | -0.30R |
| retest | 66555 | 45265 | -0.23R | 89 | -0.35R |
| no_be | 66555 | 45265 | -0.23R | 89 | -0.35R |
| quick | 66555 | 45265 | -0.23R | 89 | -0.35R |
| ride | 66555 | 45265 | -0.23R | 89 | -0.35R |
| fixed10 | 66562 | 45271 | -0.23R | 82 | -0.45R |
| conviction | 66556 | 45266 | -0.23R | 88 | -0.35R |
| scale | 66555 | 45265 | -0.23R | 89 | -0.35R |
| flat_events | 66555 | 45265 | -0.23R | 89 | -0.35R |
| night | 66625 | 45316 | -0.23R | 19 | -0.63R |

