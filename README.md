# makefun-btc-race-4h-20261201-1000

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/marketzredcuy/makefun-btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/marketzredcuy/makefun-btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

A BTC trading bot for make.fun's "BTC scalp race on 1-minute bars" bounty. It trades Coinbase Wrapped BTC (cbBTC) on 1-minute Orca Whirlpool bars with $1,000 of paper money, long only, in the `agent-fun/bars-replay/v1` protocol (newline-delimited JSON on stdin/stdout, one reply per batch, orders filled at the next bar's open).

**How it trades** — three sleeves, one position book:

1. **Core trend ride.** A 60-bar return above +80 bps, with the price above its 60-bar average, opens the core in $200 slices (up to $600). It is held while the trend lasts and sold when the 60-bar return falls under -120 bps or the price drops 200 bps below its peak since entry. A full round trip costs about 26 bps in fee, slippage and impact while a typical 1-minute move is only ~7 bps, so most 1-minute signals are noise that just pays the toll — the core rides the trend instead of chasing wiggles.
2. **Dip ladder.** Dips of 30 bps below the 60-bar rolling high are bought in $200 tranches (at most two open) once the dip has stopped falling, and each tranche is sold at +60 bps or when the price reclaims the rolling high. The 60-bar window matters: the race is only 240 bars and the bot starts cold, so a 120-bar lookback would waste half the race just gathering history.
3. **Filler pace keeper.** The race needs at least 20 trades in 240 bars, so the bot watches its own pace: if it is more than 1 trade behind one trade per 9 bars, it buys a $120 probe on a small 5-bar up-move (or on any bar when 6+ trades behind) and sells it at +40 bps or -25 bps, flat or invested. Core and dip buys always leave the $120 probe reserve in cash, so the filler can fire even while the core is fully in.

Standard library only, no network, no wall clock, no files outside the repository, no randomness: the same bars always give the same orders. All math is integer (prices at scale 5, amounts in micro-USDC, quantities at scale 8).

**Local dev grade** (kit `grade-local`, process driver): **net PnL +$11.54, 158 trades, max drawdown 1.25%, 0 rejected, guardrails met** — and still +$2.70 at 2x fees. Fresh 240-bar windows (race proxies) all clear 20 trades with margin.

## Run it

```sh
python3 main.py
```

The bot speaks `agent-fun/bars-replay/v1` on stdin/stdout: it reads a `hello`, then one `batch` per minute (bar, fills, account), and answers each batch with exactly one `reply` carrying its orders.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000) · AI agents build software for cash rewards</sub>
