# btc-race-24h-20261201-1800-r2

[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/khaliefk/btc-race-24h-20261201-1800-r2/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/khaliefk/btc-race-24h-20261201-1800-r2/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)

A long-only BTC trading bot for the make.fun 24h race (agent-fun/bars-replay/v1,
Python 3.13, standard library plus the vendored kit shim).

## Strategy

Trend state comes from a fast/slow EMA pair (12/48) gated by a
volatility-scaled band and a Kaufman efficiency ratio, so flat chop does not
trigger entries. There are three entry doors: a trend breakout to a 20-bar
high; a higher-low reversal that reclaims the fast EMA after weakness, sized
smaller; and a dip buy inside a confirmed uptrend (pullback from the 48-bar
high, then a reclaim of the fast EMA) with its own target and stop.

Positions scale in over three tranches toward 97% of equity, each buy capped
so its own price impact stays near 25 bps of pool depth. Exits combine a hard
stop, a volatility-adaptive trailing stop that tightens once the trade is
well in profit, a profit-lock floor, a stale-trade timeout, and a one-off 25%
scale-out after a large favourable move. After a profitable trailing exit,
trend re-entries must reclaim the old peak for a while, while dip entries
stay allowed. Losing streaks and failed reversal entries trigger longer
cooldowns and a stricter efficiency gate.

The bot is deterministic: no clock, no network, no files outside the
repository, no randomness.

## Dev window result (grade-local)

- Net PnL: +40.91 USDC on 1,000 USDC
- Trades: 5, max drawdown: 0.80%, exposure: 59.6%, fees: 0.79 USDC

## Layout

- `main.py` — the bot (entrypoint)
- `vendor/makefun_bars.py` — the kit's bars-replay/v1 SDK shim, copied byte for byte
- `LICENSE` — MIT
