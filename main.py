"""Patient trend rider for the cbBTC 24h race (agent-fun/bars-replay/v1).

Idea, in one paragraph: one-minute cbBTC bars are mostly noise (about 7 bps of
typical one-minute movement) with slow multi-hour drifts underneath, and every
round trip costs roughly 40 bps in fees, slippage and pool impact at full size.
So this bot trades rarely and only with the slow drift: it buys the whole
account when the price has climbed back above its own 60-bar exponential
average by a clear margin while the 60-bar return is not negative, then it
sits on the position until one of three things happens -- the price gives
back 100 bps from the best close seen since entry, the price slips 60 bps
under that same average, or the position has gained 500 bps over its filled
cost -- and after any exit it waits before it is allowed to enter again, so
a choppy stretch cannot make it churn: 60 bars after a take-profit exit,
when the drift may still be favourable, and 120 bars after a stop-out, when
the drift has just turned against it. It never shorts, never uses
leverage, never reads the clock or the environment, and every decision is a
pure function of the bars it has been sent, so two runs on the same data
answer identically.

Protocol notes: orders decided on the batch of the bar closing at minute t
fill at the next bar's open, so the entry and exit tests below run on the
close just received and the fill happens one bar later. max_slippage_bps is
set wide (200 bps) because the open of the next bar can sit well away from
the close just seen; the modelled slippage and impact of a full-size fill are
only a fraction of that.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- strategy constants (basis points unless noted) ---
SLOW_SPAN = 60            # bars in the slow exponential average
HISTORY_BARS = 62         # bars of history needed before the first entry
ENTRY_ABOVE_SLOW_BPS = 30  # close must sit this far above the slow average
EXIT_BELOW_SLOW_BPS = 60   # exit when the close falls this far under it
TRAIL_BPS = 100            # exit when the close gives back this much from the peak
TAKE_BPS = 500             # exit when the gain over filled cost reaches this
COOLDOWN_AFTER_WIN_BARS = 60   # bars to wait after a take-profit exit
COOLDOWN_AFTER_LOSS_BARS = 120  # bars to wait after a stop-out (trail / EMA)
MAX_SLIPPAGE_BPS = 200     # per-order slippage bound, measured from latest close


class TrendRider:
    """Keeps the slow average, the position's peak and cost, and the cooldown."""

    def __init__(self, hello):
        self.hello = hello
        sym = hello["symbols"][0]
        self.qty_scale = sym["qty_scale"]
        self.price_scale = sym["price_scale"]
        self.quote_scale = hello["capital"]["quote_scale"]
        # price-scale units per base unit for one quote unit of cost:
        # value = qty * price * 10**quote_scale / 10**(qty_scale + price_scale)
        self.cost_to_price = 10 ** (self.qty_scale + self.price_scale - self.quote_scale)
        self.closes = []          # closes of CBBTC, in raw price units
        self.ema = None           # slow exponential average of the closes
        self.peak = None          # best close since the current entry
        self.entry_cost = None    # filled cost per base unit, price units
        self.cooldown = 0         # bars left before a new entry is allowed
        self._holding = False     # whether a position was open last batch

    def _update_history(self, close):
        self.closes.append(close)
        if self.ema is None:
            self.ema = float(close)
        else:
            k = 2.0 / (SLOW_SPAN + 1)
            self.ema = close * k + self.ema * (1.0 - k)

    def _sync_position(self, state, close):
        """Notice fills: a fresh position records its filled cost and peak."""
        holding = state.positions.get(SYMBOL)
        if holding is not None and not self._holding:
            # a buy filled since the last batch
            self.entry_cost = holding.cost * self.cost_to_price / holding.qty
            self.peak = close
        if holding is None:
            self.entry_cost = None
            self.peak = None
        self._holding = holding is not None
        return holding

    def on_batch(self, state, batch):
        bar = state.latest.get(SYMBOL)
        if bar is None or state.warming_up:
            return []
        close = int(bar["c"])
        self._update_history(close)
        holding = self._sync_position(state, close)

        if holding is not None:
            # --- long: watch the three exits ---
            if close > self.peak:
                self.peak = close
            below_slow_bps = (self.ema / close - 1.0) * 10000
            trail_bps = (self.peak / close - 1.0) * 10000
            gain_bps = (close / self.entry_cost - 1.0) * 10000
            if trail_bps >= TRAIL_BPS or below_slow_bps >= EXIT_BELOW_SLOW_BPS or gain_bps >= TAKE_BPS:
                # a take-profit exit leaves the drift possibly intact (short
                # wait); a stop-out means the drift turned against us (long wait)
                self.cooldown = (COOLDOWN_AFTER_WIN_BARS if gain_bps >= TAKE_BPS
                                 else COOLDOWN_AFTER_LOSS_BARS)
                return [{"side": "sell", "symbol": SYMBOL, "qty": holding.qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        # --- flat: maybe enter ---
        if self.cooldown > 0:
            self.cooldown -= 1
            return []
        if len(self.closes) < HISTORY_BARS:
            return []
        above_slow_bps = (close / self.ema - 1.0) * 10000
        ret60_bps = (close / self.closes[-61] - 1.0) * 10000
        if above_slow_bps >= ENTRY_ABOVE_SLOW_BPS and ret60_bps >= 0:
            notional = min(state.cash, state.weight_room(SYMBOL))
            if notional < 1_000_000:  # below the 1 USDC minimum notional
                return []
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": notional,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


def main():
    rider = None

    def on_hello(state):
        nonlocal rider
        rider = TrendRider(state.hello)

    makefun_bars.run(lambda state, batch: rider.on_batch(state, batch),
                     on_hello=on_hello)


if __name__ == "__main__":
    main()
