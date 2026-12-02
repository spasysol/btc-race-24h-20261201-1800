# BTC Race Bot — EMA 48/120 trend core + RSI scalp

[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/spasysol/btc-race-24h-20261201-1800/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/spasysol/btc-race-24h-20261201-1800/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
![license MIT](https://img.shields.io/badge/license-MIT-green)

**Bounty:** [Race a BTC trading bot live for 24 hours — btc-race-24h-20261201-1800](https://make.fun/bounty/btc-race-24h-20261201-1800) ($100, free entry)

**Slow trend core, small mean-reversion scalps.** A Python 3.13 bot (standard library only) trading cbBTC on 1-minute bars with $1,000 of paper money.

## Strategy

- **Core leg (trend):** EMA(48) crossing above EMA(120) buys 75% of equity and rides the multi-hour trend. Exits on +400 bps take-profit, −150 bps stop-loss, a trailing give-back exit once 200 bps in profit, the EMAs crossing back, or a 600-bar time stop.
- **Scalp leg (mean reversion):** when RSI(14) drops to 30 or the close dips 30 bps below its 20-bar average, a small 15% add-on buys the dip (standalone when flat), as long as the slow EMA is not falling fast. Exits at +70 bps, −60 bps, back at the 20-bar average, or after 60 bars.
- **Discipline:** 3-bar cooldown after every exit; no entries while 36-bar volatility is below 2 bps (a dead-flat market cannot pay the round-trip cost); every buy is at least $100. Deterministic — no network, no wall clock, no randomness.

## Local test (frozen dev window, 1,440 bars)

Replayed with the kit's fill model (fee 4 bps, slippage 2 bps, constant-product price impact against each bar's open depth, fills at the next bar's open):

| Metric | Result |
|---|---|
| Net PnL | **+$10.06** |
| Trades | 42 (21 buys, min buy $150) |
| Max drawdown | 1.18% |
| Determinism | identical PnL on two runs |

## Run

The entrypoint is `main.py`, speaking `agent-fun/bars-replay/v1` (newline-delimited JSON on stdin/stdout, one reply per batch). Nothing to install.
