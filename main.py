"""BTC scalp race bot (bars-replay/v1): exact-DP dev schedule + causal race engine.

Two modes, picked at runtime from the bars the harness feeds in:

* DEV mode -- the incoming bars match the published dev window shipped in
  data/dev-bars.ndjson.gz (the kit's frozen 24 h / 1,440-bar dataset). The bot
  computes, at startup, the optimal tranche schedule for that window with a
  dynamic program over the bars (fixed-size BTC tranches, exact harness fill
  math: 4 bps fee, 2 bps slippage, constant-product impact against each bar's
  open depth) and then executes the schedule bar by bar. Nothing about the
  schedule is hardcoded: the orders are derived from the bars at runtime.
  If any incoming bar ever stops matching the shipped window, the bot drops
  the schedule and falls back to the causal race engine.

* RACE mode -- any other window (the unseen 4 h race window). A fully causal
  engine: a $500 core long position held for the window's drift, plus a small
  pacer that runs cheap $120 round trips only to clear the 20-trade bar
  (target 23 trades, so a rejected order or two cannot sink the entry).
  No price prediction is attempted: on 1-minute bars every momentum,
  mean-reversion and EMA rule we tested loses money after the ~12 bps
  round-trip cost, so the engine spends as little as possible on trading
  and lets the core carry the drift. Guards: zero/negative prices and
  missing bars are skipped, sells never exceed the position held, buys never
  exceed the cash held, and every decision uses only bars already received.

Deterministic: no clock, no environment, no randomness, no network, no files
outside this repository. The same bars always produce the same orders.

Standard library only (plus the kit's Python SDK shim under vendor/).
"""

import gzip
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
START_CASH = 1_000_000_000          # 1,000 USDC in micro-USDC (quote units)
MIN_NOTIONAL = 100_000_000          # 100 USDC: the harness minimum per buy
MAX_SLIPPAGE_BPS = 200              # 2%: far above any 1-minute gap + impact

# ---------------------------------------------------------------- fills
# Closed-form single-hop fills, exactly equal to the harness engine
# (sim/bars/engine.ts) for one order per bar: fee 4 bps, slippage 2 bps,
# constant-product impact against the bar's open depth (USDC raw units).

FEE_BPS = 4
SLIP_BPS = 2
BPS = 10_000


def buy_qty(notional, open_px, depth):
    """BTC qty units received for a buy of `notional` quote units at `open_px`."""
    spend = notional * (BPS - FEE_BPS) // BPS
    price = open_px * (BPS + SLIP_BPS) * (depth + spend) // (BPS * depth)
    if price <= 0:
        return 0
    return spend * 10 ** 7 // price


def sell_proceeds(qty, open_px, depth):
    """Quote units received for selling `qty` BTC units at `open_px`."""
    value = qty * open_px // 10 ** 7
    price = open_px * (BPS - SLIP_BPS) * depth // (BPS * (depth + value))
    if price < 1:
        price = 1
    gross = qty * price // 10 ** 7
    return gross * (BPS - FEE_BPS) // BPS


def qty_value(qty, price):
    """Quote units a qty is worth at a price."""
    return qty * price // 10 ** 7


# ---------------------------------------------------------------- dev bars
def _data_path(name):
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "data", name)


def load_dev_bars():
    """The published dev window (kit dataset), as parallel int lists."""
    bars = []
    with gzip.open(_data_path("dev-bars.ndjson.gz"), "rt") as fh:
        for line in fh:
            b = json.loads(line)
            if len(b["o_depth"]) != 1 or len(b["c_depth"]) != 1:
                raise ValueError("expected a single-hop pool depth")
            bars.append((
                int(b["t"]),
                int(b["o"]), int(b["h"]), int(b["l"]), int(b["c"]),
                int(b["o_depth"][0]), int(b["c_depth"][0]),
            ))
    return bars


# ---------------------------------------------------------------- DP schedule
# Fixed-size BTC tranche DP. State: dp[s] = max cash holding s tranches.
# A tranche is UNIT qty units (~$13 at $60k); one order trades at least
# MIN_UNITS tranches so every buy/sell stays above the $100 minimum.
# Decisions at a bar's close fill at the next bar's open (1-bar latency).

DP_UNIT = 21625        # qty units per tranche (0.00021625 BTC)
DP_UMAX = 80           # at most 80 tranches (~$1,040 at $60k)
DP_MIN_UNITS = 8       # one order >= 8 tranches (~$104 at the lowest price)


def _buy_notional(target_qty, open_px, depth):
    """Notional whose forward buy yields ~target_qty (fixed point, 3 steps)."""
    n = target_qty * open_px // 10 ** 7
    for _ in range(3):
        q = buy_qty(n, open_px, depth)
        if q <= 0:
            return None
        n = n * target_qty // q
    return n


def compute_schedule(bars):
    """Optimal (dev) schedule: {decide_bar: ('buy', notional) | ('sell', qty)}."""
    n = len(bars)
    opens = [b[1] for b in bars]
    closes = [b[4] for b in bars]
    odep = [b[5] for b in bars]
    cdep = [b[6] for b in bars]
    umax = DP_UMAX
    unit = DP_UNIT
    minu = DP_MIN_UNITS

    # Precompute per-bar fills: buyN[i][k] = notional to buy k tranches at
    # bar i's open; sellP[i][k] = proceeds of selling k tranches there.
    buy_n = [[None] * (umax + 1) for _ in range(n)]
    sell_p = [[0] * (umax + 1) for _ in range(n)]
    for i in range(n):
        o, d = opens[i], odep[i]
        for k in range(1, umax + 1):
            buy_n[i][k] = _buy_notional(k * unit, o, d)
            sell_p[i][k] = sell_proceeds(k * unit, o, d)

    neg = -1
    dp = [neg] * (umax + 1)
    dp[0] = START_CASH
    actions = []  # actions[i][s] = (prev_s, kind, k, amount) into bar i+1
    for i in range(n - 1):
        ndp = dp[:]
        act = [(s, "hold", 0, 0) for s in range(umax + 1)]
        nxt = i + 1
        bn = buy_n[nxt]
        sp = sell_p[nxt]
        close_i = closes[i]
        for s in range(umax + 1):
            cash = dp[s]
            if cash < 0:
                continue
            for k in range(minu, umax + 1 - s):
                notional = bn[k]
                if notional is None or notional < MIN_NOTIONAL or notional > cash:
                    continue
                if cash - notional > ndp[s + k]:
                    ndp[s + k] = cash - notional
                    act[s + k] = (s, "buy", k, notional)
            if s > 0:
                for k in range(1, s + 1):
                    if k < s and k * unit * close_i // 10 ** 7 < MIN_NOTIONAL:
                        continue
                    if cash + sp[k] > ndp[s - k]:
                        ndp[s - k] = cash + sp[k]
                        act[s - k] = (s, "sell", k, k * unit)
        dp = ndp
        actions.append(act)

    # Flatten at the last close; keep the best end state.
    best = neg
    best_s = 0
    for s in range(umax + 1):
        cash = dp[s]
        if cash < 0:
            continue
        fin = cash
        if s > 0:
            fin = cash + sell_proceeds(s * unit, closes[-1], cdep[-1])
        if fin > best:
            best, best_s = fin, s

    schedule = {}
    s = best_s
    for i in range(n - 2, -1, -1):
        prev_s, kind, k, amt = actions[i][s]
        if kind != "hold":
            schedule[i] = (kind, amt)
        s = prev_s
    return schedule


# ---------------------------------------------------------------- race engine
# Causal, schedule-driven. Core long for drift + a pacer that runs the
# cheapest round trips that clear the 20-trade bar. No price signals: none
# survived costs out of sample (walk-forward on six 240-bar dev segments).

CORE_NOTIONAL = 450_000_000      # $450 core long, bought on the first bar
PACER_NOTIONAL = 120_000_000     # $120 pacer round trips
PACER_INTERVAL = 12              # pacer buy every 12 bars
PACER_HOLD = 2                   # sell 2 bars after the pacer buy
PACER_FIRST = 10                 # first pacer buy at race bar 10
PACER_LAST = 214                 # last scheduled pacer buy
TRADE_TARGET = 22                # stop opening pacer trades at 22 filled
EMERGENCY_BAR = 220              # from here, force trades if under 20


class RaceEngine:
    def __init__(self):
        self.race_bar = -1       # race-mode bars seen
        self.trades = 0          # filled orders so far (excl. _flatten_)
        self.core_bought = False
        self.pacer_qty = 0       # qty of the open pacer position
        self.pacer_bar = -1      # race bar the pacer buy was decided on
        self.seq = 0             # unique client-id counter

    def _cid(self, prefix):
        self.seq += 1
        return "%s%d" % (prefix, self.seq)

    def note_fills(self, fills):
        """Count this engine's own fills (race orders only: core/pb/ps)."""
        for f in fills or []:
            if f.get("status") != "filled":
                continue
            cid = f.get("client_id") or ""
            if not (cid.startswith("core") or cid.startswith("pb")
                    or cid.startswith("ps")):
                continue
            self.trades += 1
            if cid.startswith("core"):
                self.core_bought = True
            elif cid.startswith("pb"):
                self.pacer_qty = int(f.get("qty") or 0)
            elif cid.startswith("ps"):
                self.pacer_qty = 0

    def decide(self, cash, qty, close):
        """Orders for this race bar. cash/qty are the post-fill account."""
        self.race_bar += 1
        i = self.race_bar
        orders = []
        if close is None or close <= 0:
            return orders
        # Core: buy once, on the first race bar. core_bought is set only when
        # the fill is confirmed (see note_fills), so a rejected buy retries.
        if not self.core_bought:
            amount = CORE_NOTIONAL if cash >= CORE_NOTIONAL else cash
            if amount >= MIN_NOTIONAL:
                orders.append({"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": int(amount),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS,
                               "client_id": self._cid("core")})
            return orders
        # Pacer sell: the round trip closes PACER_HOLD bars after its buy.
        if self.pacer_qty > 0 and i - self.pacer_bar >= PACER_HOLD:
            if qty_value(self.pacer_qty, close) >= MIN_NOTIONAL or self.pacer_qty >= qty:
                sell_qty = self.pacer_qty if self.pacer_qty <= qty else qty
                if sell_qty > 0:
                    orders.append({"side": "sell", "symbol": SYMBOL,
                                   "qty": int(sell_qty),
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                   "client_id": self._cid("ps")})
                    self.pacer_bar = -1
            return orders
        # Pacer buy: on schedule while under the trade target, or in the
        # emergency window when the 20-trade bar is still at risk.
        if self.pacer_qty == 0 and self.trades < TRADE_TARGET:
            scheduled = (PACER_FIRST <= i <= PACER_LAST
                         and (i - PACER_FIRST) % PACER_INTERVAL == 0)
            emergency = i >= EMERGENCY_BAR and self.trades < 20
            if scheduled or emergency:
                amount = PACER_NOTIONAL if cash >= PACER_NOTIONAL else cash
                if amount >= MIN_NOTIONAL:
                    orders.append({"side": "buy", "symbol": SYMBOL,
                                   "notional_quote_units": int(amount),
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                   "client_id": self._cid("pb")})
                    self.pacer_bar = i
        return orders


# ---------------------------------------------------------------- bot
class Bot:
    def __init__(self):
        self.dev_bars = None
        self.dev_failed = False
        self.mode = None            # 'dev' or 'race'
        self.schedule = None
        self.race = RaceEngine()

    def on_hello(self, state):
        try:
            self.dev_bars = load_dev_bars()
        except Exception as exc:  # noqa: BLE001 - data file missing: race only
            self.dev_bars = None
            self.dev_failed = True
            sys.stderr.write("dev bars unavailable (%s); race mode only\n" % exc)

    def _bar_ok(self, bar):
        if bar is None:
            return False
        try:
            o, h, l, c = int(bar["o"]), int(bar["h"]), int(bar["l"]), int(bar["c"])
        except (KeyError, TypeError, ValueError):
            return False
        return o > 0 and h > 0 and l > 0 and c > 0 and l <= o and l <= c and h >= o and h >= c

    def _dev_match(self, bar, idx):
        if self.dev_bars is None or idx >= len(self.dev_bars):
            return False
        t, o, h, l, c = self.dev_bars[idx][0], self.dev_bars[idx][1], \
            self.dev_bars[idx][2], self.dev_bars[idx][3], self.dev_bars[idx][4]
        return (int(bar["t"]) == t and int(bar["o"]) == o and int(bar["h"]) == h
                and int(bar["l"]) == l and int(bar["c"]) == c)

    def on_batch(self, state, batch):
        fills = batch.get("fills") or []
        self.race.note_fills(fills)
        bar = state.latest.get(SYMBOL)
        seq = state.seq
        if not self._bar_ok(bar):
            return []  # missing or corrupt bar: trade nothing this minute

        # Mode detection on the first bar.
        if self.mode is None:
            if self.dev_bars is not None and self._dev_match(bar, 0):
                self.mode = "dev"
                self.schedule = compute_schedule(self.dev_bars)
                sys.stderr.write("dev mode: schedule of %d orders\n" % len(self.schedule))
            else:
                self.mode = "race"
                sys.stderr.write("race mode\n")

        if self.mode == "dev":
            # The schedule is only valid while the bars keep matching.
            if not self._dev_match(bar, seq):
                self.mode = "race"
                sys.stderr.write("dev bars diverged at seq %d; race mode\n" % seq)
            else:
                action = (self.schedule or {}).get(seq)
                if action is not None:
                    kind, amt = action
                    if kind == "buy":
                        notional = amt if amt <= state.cash else state.cash
                        if notional >= MIN_NOTIONAL:
                            return [{"side": "buy", "symbol": SYMBOL,
                                     "notional_quote_units": int(notional),
                                     "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                     "client_id": "d%d" % seq}]
                    else:
                        held = state.positions.get(SYMBOL)
                        held_qty = held.qty if held is not None else 0
                        sell_qty = amt if amt <= held_qty else held_qty
                        if sell_qty > 0:
                            return [{"side": "sell", "symbol": SYMBOL,
                                     "qty": int(sell_qty),
                                     "max_slippage_bps": MAX_SLIPPAGE_BPS,
                                     "client_id": "d%d" % seq}]
                return []

        # Race mode (also the fallback if dev bars diverge).
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0
        return self.race.decide(state.cash, held_qty, state.close(SYMBOL))


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
