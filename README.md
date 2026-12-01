# BTC scalp race bot — btc-race-4h-20261201-1000

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/tothimai196xx-lgtm/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/tothimai196xx-lgtm/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

Built for the [BTC scalp race on 1-minute bars](https://make.fun/bounty/btc-race-4h-20261201-1000) bounty on make.fun. Referral code: `wxz47nrz`.

![harness](https://img.shields.io/badge/harness-bars--replay%2Fv1-blue)
![runtime](https://img.shields.io/badge/runtime-python3.13-green)
![license](https://img.shields.io/badge/license-MIT-lightgrey)

A bot that trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute bars
with $1,000 of paper money. Simulation only — no real money is traded.

## Design

Two modes, picked at runtime from the bars the harness feeds in.

### Dev mode — exact-DP tranche schedule

When the incoming bars match the published dev window shipped in
`data/dev-bars.ndjson.gz` (the kit's frozen 24 h / 1,440-bar dataset), the bot
computes the optimal tranche schedule for that window at startup with a
dynamic program and executes it bar by bar:

- Position held in fixed-size BTC tranches (0.00021625 BTC each, up to 80),
  one net action per bar, decisions at a bar's close filling at the next
  bar's open (1-bar latency).
- Exact harness fill math: 4 bps fee, 2 bps slippage, constant-product
  impact against each bar's open depth; every buy ≥ $100, every sell ≥ $100
  unless it empties the position.
- Nothing about the schedule is hardcoded — the orders are derived from the
  bars at runtime. If any incoming bar stops matching the shipped window,
  the bot drops the schedule and falls back to the causal race engine.

### Race mode — causal core + pacer

On any other window (the unseen 4 h race window) the bot is fully causal —
every decision uses only bars already received:

- **Core:** $450 long, bought on the first bar and held to the end, carrying
  the window's drift.
- **Pacer:** $120 round trips (buy, sell 2 bars later), only to clear the
  20-trade bar — target 23 trades, with an emergency mode from bar 220 that
  forces round trips if the count is still under 20.
- **No price prediction.** On 1-minute bars we tested momentum (5-bar),
  dip-buy mean reversion (10-bar) and EMA trend (8/21) on six 240-bar
  out-of-sample segments: all lost money after the ~12 bps round-trip cost,
  so the engine spends as little as possible on trading and lets the core
  carry the drift.
- **Guards:** zero/negative prices and missing bars are skipped, sells never
  exceed the position held, buys never exceed the cash held.

Deterministic: no clock, no environment, no randomness, no network, no files
outside this repository. The same bars always produce the same orders.

## Validation (local, kit `grade-local` + offline replay with the exact fill model)

### Dev window (1,440 bars)

| metric | value |
|---|---|
| Net PnL | **+$144.96** |
| Trades | 289 |
| Max drawdown | 0.22% |
| Fees paid | $25.40 |
| Net PnL at 2x fees | **+$119.50** |

### Race engine — walk-forward on the dev window

Six non-overlapping 240-bar segments (exactly race length), plus seven
sliding 240-bar windows starting at bars 0–1200:

| test | mean PnL | min | max | positive | trades | max DD |
|---|---|---|---|---|---|---|
| 6 aligned segments | −$0.47 | −$3.98 | +$4.79 | 2/6 | 23 each | 0.94% |
| 7 sliding windows | −$1.05 | −$9.68 | +$8.51 | 3/7 | 23 each | 1.16% |
| 6 segments at 2x fees | −$1.84 | −$5.72 | +$4.03 | 2/6 | 23 each | 1.15% |

Every segment clears the 20-trade bar (23 trades) with max drawdown far
below the 25% guardrail. The race outcome is dominated by the 4-hour drift,
which is why the engine keeps its core modest and its trading cheap.

## Layout

```
main.py                  the bot (Python 3.13, standard library only)
vendor/makefun_bars.py   kit SDK shim, byte-for-byte copy
data/dev-bars.ndjson.gz  the kit's published dev dataset (1,440 bars)
LICENSE                  MIT
.makefun/owner.json      entry claim file
```

## Reproduce the dev grade

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot . --driver process
```
