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

- Expectancy: **-0.31R** per position (95% interval -0.70R to +0.26R); -$3.89 per position
- Verdict: too early to tell (72 positions, 51 losses, win rate 22%)
- Viable: no (gross -2.0 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$280.31; at 1.5x slippage -$319.50; at 2x -$358.69
- Max drawdown $367.77 (36.4%, equity); liquidations 0; fees $113.21; funding paid +$1.43
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094

### loose

- Expectancy: **-0.24R** per position (95% interval -0.41R to -0.09R); -$3.31 per position
- Verdict: judged (282 positions, 195 losses, win rate 27%)
- Viable: no (gross -10.2 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$933.86; at 1.5x slippage -$1,080.15; at 2x -$1,226.43
- Max drawdown $947.99 (93.5%, equity); liquidations 0; fees $430.46; funding paid +$6.14
- Skips: bias 48396, used 15131, room 10674, event 3368, extension 3106, cascade 1094, chase 583, symbol_open 564
- Against base: base took 56 it refused (mean -0.24R); it took 266 base did not (mean -0.23R)

### score70

- Expectancy: **-0.21R** per position (95% interval -0.87R to +0.86R); -$3.32 per position
- Verdict: too early to tell (33 positions, 24 losses, win rate 20%)
- Viable: no (gross 24.2 bps vs costs 17.0 bps per position)
- Concentration: SOL carries 100% of the positive net (concentrated)
- Net -$109.49; at 1.5x slippage -$127.08; at 2x -$144.67
- Max drawdown $235.48 (23.4%, equity); liquidations 0; fees $50.21; funding paid +$1.09
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 41 it refused (mean -0.41R); it took 2 base did not (mean -0.75R)

### score80

- Expectancy: **-0.43R** per position (interval n/a (under 10 positions with an R, or one day)); -$4.41 per position
- Verdict: too early to tell (2 positions, 1 losses, win rate 50%)
- Viable: no (gross -20.2 bps vs costs 17.1 bps per position)
- Concentration: BTC carries 100% of the positive net (concentrated)
- Net -$8.83; at 1.5x slippage -$10.01; at 2x -$11.19
- Max drawdown $17.51 (1.7%, equity); liquidations 0; fees $3.38; funding paid +$0.16
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 70 it refused (mean -0.31R); it took 0 base did not (mean n/a)

### confirm

- Expectancy: **-0.32R** per position (95% interval -0.76R to +0.42R); -$4.06 per position
- Verdict: too early to tell (57 positions, 41 losses, win rate 23%)
- Viable: no (gross 1.1 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$231.32; at 1.5x slippage -$262.29; at 2x -$293.27
- Max drawdown $347.18 (34.5%, equity); liquidations 0; fees $88.48; funding paid +$1.25
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 16 it refused (mean -0.33R); it took 1 base did not (mean -1.00R)

### stop5m

- Expectancy: **-0.48R** per position (95% interval -0.70R to -0.22R); -$4.80 per position
- Verdict: judged (106 positions, 81 losses, win rate 21%)
- Viable: no (gross -26.9 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$508.99; at 1.5x slippage -$568.74; at 2x -$628.50
- Max drawdown $521.26 (51.6%, equity); liquidations 0; fees $172.48; funding paid +$0.80
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 55 shared, mean difference -0.03R (99.6% interval -0.18R to +0.11R)

### retest

- Expectancy: **-0.43R** per position (95% interval -0.69R to -0.13R); -$4.92 per position
- Verdict: too early to tell (64 positions, 47 losses, win rate 23%)
- Viable: no (gross -27.0 bps vs costs 13.6 bps per position)
- Concentration: none
- Net -$315.17; at 1.5x slippage -$343.24; at 2x -$371.31
- Max drawdown $417.09 (38.0%, equity); liquidations 0; fees $80.64; funding paid +$0.91
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 59 shared, mean difference +0.20R (99.6% interval +0.02R to +0.54R)

### no_be

- Expectancy: **-0.35R** per position (95% interval -0.74R to +0.22R); -$4.44 per position
- Verdict: too early to tell (71 positions, 55 losses, win rate 19%)
- Viable: no (gross -4.7 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$315.55; at 1.5x slippage -$354.21; at 2x -$392.87
- Max drawdown $381.36 (37.8%, equity); liquidations 0; fees $111.70; funding paid +$1.43
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 71 shared, mean difference -0.05R (99.6% interval -0.12R to +0.00R)

### quick

- Expectancy: **-0.36R** per position (95% interval -0.66R to -0.01R); -$4.32 per position
- Verdict: too early to tell (72 positions, 51 losses, win rate 22%)
- Viable: no (gross -15.5 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$311.25; at 1.5x slippage -$348.63; at 2x -$386.02
- Max drawdown $337.16 (33.4%, equity); liquidations 0; fees $113.24; funding paid +$1.13
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 72 shared, mean difference -0.05R (99.6% interval -0.53R to +0.17R)

### ride

- Expectancy: **-0.31R** per position (95% interval -0.70R to +0.26R); -$3.89 per position
- Verdict: too early to tell (72 positions, 51 losses, win rate 22%)
- Viable: no (gross -2.0 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$280.31; at 1.5x slippage -$319.50; at 2x -$358.69
- Max drawdown $367.77 (36.4%, equity); liquidations 0; fees $113.21; funding paid +$1.43
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 72 shared, mean difference +0.00R (99.6% interval +0.00R to +0.00R)

### fixed10

- Expectancy: **-0.32R** per position (95% interval -0.71R to +0.25R); -$0.99 per position
- Verdict: too early to tell (73 positions, 52 losses, win rate 21%)
- Viable: no (gross -3.1 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$72.53; at 1.5x slippage -$91.46; at 2x -$110.40
- Max drawdown $206.08 (20.5%, equity); liquidations 0; fees $54.69; funding paid +$0.84
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 0 it refused (mean n/a); it took 1 base did not (mean -1.00R)

### conviction

- Expectancy: **-0.31R** per position (95% interval -0.70R to +0.26R); -$2.61 per position
- Verdict: too early to tell (72 positions, 51 losses, win rate 22%)
- Viable: no (gross -2.0 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$187.83; at 1.5x slippage -$214.38; at 2x -$240.93
- Max drawdown $296.51 (29.5%, equity); liquidations 0; fees $76.45; funding paid +$1.26
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 0 it refused (mean n/a); it took 0 base did not (mean n/a)

### scale

- Expectancy: **-0.36R** per position (95% interval -0.67R to +0.05R); -$4.36 per position
- Verdict: too early to tell (72 positions, 53 losses, win rate 23%)
- Viable: no (gross -11.7 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$314.11; at 1.5x slippage -$351.23; at 2x -$388.36
- Max drawdown $337.48 (33.4%, equity); liquidations 0; fees $110.79; funding paid +$1.06
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 72 shared, mean difference -0.04R (99.6% interval -0.39R to +0.14R)

### flat_events

- Expectancy: **-0.31R** per position (95% interval -0.70R to +0.26R); -$3.89 per position
- Verdict: too early to tell (72 positions, 51 losses, win rate 22%)
- Viable: no (gross -2.0 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$280.31; at 1.5x slippage -$319.50; at 2x -$358.69
- Max drawdown $367.77 (36.4%, equity); liquidations 0; fees $113.21; funding paid +$1.43
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base (same entries): 72 shared, mean difference +0.00R (99.6% interval +0.00R to +0.00R)

### night

- Expectancy: **-0.66R** per position (95% interval -0.88R to -0.39R); -$8.48 per position
- Verdict: too early to tell (15 positions, 10 losses, win rate 17%)
- Viable: no (gross -44.6 bps vs costs 17.0 bps per position)
- Concentration: none
- Net -$127.17; at 1.5x slippage -$135.74; at 2x -$144.30
- Max drawdown $142.37 (14.1%, equity); liquidations 0; fees $25.16; funding paid +$0.00
- Skips: bias 48396, used 15131, regime 11212, event 3368, structure 1685, extension 1578, kind 1270, cascade 1094
- Against base: base took 57 it refused (mean -0.22R); it took 0 base did not (mean n/a)

## How the losers ended

```
How the losers ended (positions closed at a loss)
base: 51 losers of 72 positions · stop hit 50 (avg -0.99R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 15 · stop hit 15 · liquidated 0 · other 0
  ETH: 16 · stop hit 16 · liquidated 0 · other 0
  SOL: 20 · stop hit 19 · liquidated 0 · other 1
loose: 195 losers of 282 positions · stop hit 184 (avg -0.93R) · liquidated 0 (avg n/a) · other 11 (time 11)
  BTC: 46 · stop hit 36 · liquidated 0 · other 10
  ETH: 69 · stop hit 69 · liquidated 0 · other 0
  SOL: 80 · stop hit 79 · liquidated 0 · other 1
score70: 24 losers of 33 positions · stop hit 24 (avg -0.99R) · liquidated 0 (avg n/a) · other 0
  BTC: 7 · stop hit 7 · liquidated 0 · other 0
  ETH: 10 · stop hit 10 · liquidated 0 · other 0
  SOL: 7 · stop hit 7 · liquidated 0 · other 0
score80: 1 losers of 2 positions · stop hit 1 (avg -1.00R) · liquidated 0 (avg n/a) · other 0
  SOL: 1 · stop hit 1 · liquidated 0 · other 0
confirm: 41 losers of 57 positions · stop hit 41 (avg -0.98R) · liquidated 0 (avg n/a) · other 0
  BTC: 13 · stop hit 13 · liquidated 0 · other 0
  ETH: 12 · stop hit 12 · liquidated 0 · other 0
  SOL: 16 · stop hit 16 · liquidated 0 · other 0
stop5m: 81 losers of 106 positions · stop hit 80 (avg -0.93R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 26 · stop hit 26 · liquidated 0 · other 0
  ETH: 25 · stop hit 24 · liquidated 0 · other 1
  SOL: 30 · stop hit 30 · liquidated 0 · other 0
retest: 47 losers of 64 positions · stop hit 45 (avg -0.99R) · liquidated 0 (avg n/a) · other 2 (time 2)
  BTC: 15 · stop hit 14 · liquidated 0 · other 1
  ETH: 16 · stop hit 16 · liquidated 0 · other 0
  SOL: 16 · stop hit 15 · liquidated 0 · other 1
no_be: 55 losers of 71 positions · stop hit 54 (avg -0.95R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  ETH: 19 · stop hit 19 · liquidated 0 · other 0
  SOL: 20 · stop hit 19 · liquidated 0 · other 1
quick: 51 losers of 72 positions · stop hit 50 (avg -0.99R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 15 · stop hit 15 · liquidated 0 · other 0
  ETH: 16 · stop hit 16 · liquidated 0 · other 0
  SOL: 20 · stop hit 19 · liquidated 0 · other 1
ride: 51 losers of 72 positions · stop hit 50 (avg -0.99R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 15 · stop hit 15 · liquidated 0 · other 0
  ETH: 16 · stop hit 16 · liquidated 0 · other 0
  SOL: 20 · stop hit 19 · liquidated 0 · other 1
fixed10: 52 losers of 73 positions · stop hit 51 (avg -0.99R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  ETH: 16 · stop hit 16 · liquidated 0 · other 0
  SOL: 20 · stop hit 19 · liquidated 0 · other 1
conviction: 51 losers of 72 positions · stop hit 50 (avg -0.99R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 15 · stop hit 15 · liquidated 0 · other 0
  ETH: 16 · stop hit 16 · liquidated 0 · other 0
  SOL: 20 · stop hit 19 · liquidated 0 · other 1
scale: 53 losers of 72 positions · stop hit 52 (avg -0.97R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 16 · stop hit 16 · liquidated 0 · other 0
  ETH: 17 · stop hit 17 · liquidated 0 · other 0
  SOL: 20 · stop hit 19 · liquidated 0 · other 1
flat_events: 51 losers of 72 positions · stop hit 50 (avg -0.99R) · liquidated 0 (avg n/a) · other 1 (time 1)
  BTC: 15 · stop hit 15 · liquidated 0 · other 0
  ETH: 16 · stop hit 16 · liquidated 0 · other 0
  SOL: 20 · stop hit 19 · liquidated 0 · other 1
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
| base | 66558 | 45268 | -0.23R | 86 | -0.35R |
| loose | 64993 | 44137 | -0.22R | 1651 | -0.27R |
| score70 | 66612 | 45307 | -0.23R | 32 | -0.15R |
| score80 | 66642 | 45328 | -0.23R | 2 | -0.43R |
| confirm | 66579 | 45284 | -0.23R | 65 | -0.30R |
| stop5m | 66505 | 45234 | -0.23R | 139 | -0.37R |
| retest | 66558 | 45268 | -0.23R | 86 | -0.35R |
| no_be | 66558 | 45268 | -0.23R | 86 | -0.35R |
| quick | 66558 | 45268 | -0.23R | 86 | -0.35R |
| ride | 66558 | 45268 | -0.23R | 86 | -0.35R |
| fixed10 | 66558 | 45268 | -0.23R | 86 | -0.35R |
| conviction | 66559 | 45269 | -0.23R | 85 | -0.34R |
| scale | 66558 | 45268 | -0.23R | 86 | -0.35R |
| flat_events | 66558 | 45268 | -0.23R | 86 | -0.35R |
| night | 66625 | 45316 | -0.23R | 19 | -0.63R |

