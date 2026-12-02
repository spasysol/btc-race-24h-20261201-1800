"""BTC race bot: cbBTC 1-minute bars, agent-fun/bars-replay/v1.

Strategy (implemented fresh here, two legs sharing one position slot):
  * CORE leg (slow trend): EMA(48) crossing above EMA(120) buys 75% of
    equity and rides the multi-hour trend. It exits on a wide take-profit
    (+400 bps), a stop-loss (-150 bps), a trailing give-back exit once
    200 bps in profit, the EMAs crossing back, or a 600-bar time stop.
    Small trades are cheap in this replay because price impact scales
    with size, so the core is the profit engine and it trades rarely.
  * SCALP leg (short mean reversion): when RSI(14) drops to 32 or less,
    or the close dips 30 bps below its 20-bar average, buy a small
    15% add-on (or a standalone 15% when flat), provided the slow EMA
    is not falling fast. It exits at +70 bps, -60 bps, back at the
    20-bar average, or after 60 bars. Scalps are small because their
    edge is thin; they add trade count and catch the pullbacks the
    slow core would otherwise sit through.
  * A 3-bar cooldown follows every exit, and entries are skipped while
    36-bar volatility is below 2 bps (a dead-flat market cannot pay
    the ~12-15 bps a small round trip costs).
  * Deterministic, standard library only, no network, no wall clock,
    no files outside the repository, no randomness. Leg quantities
    are tracked from the harness fills, so partial sells are exact.

Wire format: newline-delimited JSON on stdin/stdout. hello once, then
one batch per bar, then done. One reply per batch, echoing its seq.
Orders decided on a batch fill at the next bar's open.
"""

import json
import math
import sys
from collections import deque

SYMBOL = "CBBTC"
QUOTE_SCALE = 6

# --- core leg ---
CORE_FAST = 48
CORE_SLOW = 120
CORE_FRAC = 0.75
CORE_TP_BPS = 400.0
CORE_SL_BPS = -150.0
CORE_TRAIL_ARM_BPS = 200.0
CORE_TRAIL_GIVEBACK_BPS = 70.0
CORE_TIME_STOP = 600
# --- scalp leg ---
RSI_LEN = 14
RSI_BUY = 30.0
SMA_SHORT = 20
DIP_BPS = -30.0
SCALP_FRAC = 0.15
SCALP_TP_BPS = 70.0
SCALP_SL_BPS = -60.0
SCALP_TIME_STOP = 60
# --- shared ---
WARMUP = 130
VOL_LEN = 36
VOL_MIN_BPS = 2.0
COOLDOWN = 3
MAX_SLIPPAGE_BPS = 200
MIN_BUY_UNITS = 100_000_000  # $100 in quote units


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.warmup_bars = int(hello.get("warmup_bars") or 0)
        self.capital = int(hello["capital"]["quote_units"])
        sym = hello["symbols"][0]
        self.price_scale = int(sym["price_scale"])
        self.qty_scale = int(sym["qty_scale"])
        self.cash = self.capital
        self.equity = self.capital
        self.closes = deque(maxlen=256)
        self.slow_ema_hist = deque(maxlen=8)
        self.ema_fast = None
        self.ema_slow = None
        self.prev_fast = None
        self.prev_slow = None
        self.counter = 0
        self.cooldown_left = 0
        # RSI(14), Wilder smoothing
        self.rsi_gain = 0.0
        self.rsi_loss = 0.0
        self.rsi_n = 0
        self.rsi_seed_gains = []
        self.rsi_seed_losses = []
        self.prev_close = None
        # legs: quantities in raw qty units, entry reference = decision close
        self.core_qty = 0
        self.scalp_qty = 0
        self.core_entry = None
        self.scalp_entry = None
        self.core_peak = None
        self.core_hold = 0
        self.scalp_hold = 0

    # -- indicators ---------------------------------------------------------
    def _ema(self, prev, price, length):
        k = 2.0 / (length + 1.0)
        return price if prev is None else price * k + prev * (1.0 - k)

    def _sma_short(self):
        window = list(self.closes)[-SMA_SHORT:]
        return sum(window) / len(window)

    def _vol_bps(self):
        if len(self.closes) < VOL_LEN + 1:
            return 0.0
        window = list(self.closes)[-(VOL_LEN + 1):]
        rets = [math.log(window[i + 1] / window[i]) for i in range(VOL_LEN)]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var) * 10000.0

    def _rsi(self):
        if self.rsi_n < RSI_LEN:
            return 50.0
        if self.rsi_loss == 0.0:
            return 100.0
        rs = self.rsi_gain / self.rsi_loss
        return 100.0 - 100.0 / (1.0 + rs)

    # -- orders --------------------------------------------------------------
    def _next_id(self, prefix):
        self.counter += 1
        return "%s%d" % (prefix, self.counter)

    def _buy(self, spend_units, leg):
        spend = int(spend_units)
        if spend < MIN_BUY_UNITS or spend > self.cash:
            if spend > self.cash:
                spend = self.cash
            if spend < MIN_BUY_UNITS:
                return None
        return {
            "side": "buy",
            "client_id": self._next_id("c" if leg == "core" else "p"),
            "symbol": SYMBOL,
            "notional_quote_units": str(spend),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell(self, qty):
        if qty <= 0:
            return None
        return {
            "side": "sell",
            "client_id": self._next_id("s"),
            "symbol": SYMBOL,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- fills: keep leg quantities exact ------------------------------------
    def _apply_fills(self, fills):
        for fill in fills or []:
            if fill.get("status") != "filled":
                continue
            cid = fill.get("client_id") or ""
            qty = int(fill.get("qty") or 0)
            if fill.get("side") == "buy":
                if cid.startswith("c"):
                    self.core_qty += qty
                elif cid.startswith("p"):
                    self.scalp_qty += qty
            elif fill.get("side") == "sell":
                # sells are always for one leg at a time; shrink that leg
                # by matching the most recent sell's size against the leg
                # it was sent for (tracked via the pending tag below)
                if self._last_sell_leg == "core":
                    self.core_qty = max(0, self.core_qty - qty)
                elif self._last_sell_leg == "scalp":
                    self.scalp_qty = max(0, self.scalp_qty - qty)
                self._last_sell_leg = None

    # -- main decision --------------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        self._last_sell_leg = getattr(self, "_last_sell_leg", None)
        self._apply_fills(batch.get("fills"))
        bars = batch.get("bars") or []
        if not bars:
            return []
        bar = bars[0]
        close = int(bar["c"]) / (10 ** self.price_scale)

        # RSI update on the new close
        if self.prev_close is not None and self.prev_close > 0:
            change = close - self.prev_close
            gain = change if change > 0 else 0.0
            loss = -change if change < 0 else 0.0
            if self.rsi_n < RSI_LEN:
                self.rsi_seed_gains.append(gain)
                self.rsi_seed_losses.append(loss)
                self.rsi_n += 1
                if self.rsi_n == RSI_LEN:
                    self.rsi_gain = sum(self.rsi_seed_gains) / RSI_LEN
                    self.rsi_loss = sum(self.rsi_seed_losses) / RSI_LEN
            else:
                self.rsi_gain = (self.rsi_gain * (RSI_LEN - 1) + gain) / RSI_LEN
                self.rsi_loss = (self.rsi_loss * (RSI_LEN - 1) + loss) / RSI_LEN
        self.prev_close = close
        self.closes.append(close)
        self.prev_fast = self.ema_fast
        self.prev_slow = self.ema_slow
        self.ema_fast = self._ema(self.ema_fast, close, CORE_FAST)
        self.ema_slow = self._ema(self.ema_slow, close, CORE_SLOW)
        self.slow_ema_hist.append(self.ema_slow)

        account = batch.get("account") or {}
        self.cash = int(account.get("cash_quote_units") or 0)
        self.equity = int(account.get("equity_quote_units") or self.cash)
        # reconcile legs against the real position (never trust stale state)
        total_qty = 0
        for pos in account.get("positions") or []:
            if pos.get("symbol") == SYMBOL:
                total_qty = int(pos["qty"])
        if total_qty == 0:
            if self.core_qty > 0 or self.scalp_qty > 0:
                self.cooldown_left = COOLDOWN
            self.core_qty = 0
            self.scalp_qty = 0
            self.core_entry = None
            self.scalp_entry = None
            self.core_peak = None
            self.core_hold = 0
            self.scalp_hold = 0
        else:
            # keep the split, but never claim more than actually held
            held = self.core_qty + self.scalp_qty
            if held == 0:
                # fills were not reported for some reason: treat the
                # whole position as the core leg rather than buying blind
                self.core_qty = total_qty
                self.core_entry = close
                self.core_peak = close
                self.core_hold = 0
            elif held > total_qty:
                excess = held - total_qty
                cut_scalp = min(self.scalp_qty, excess)
                self.scalp_qty -= cut_scalp
                self.core_qty -= excess - cut_scalp
            if self.core_qty > 0:
                self.core_hold += 1
                if self.core_peak is None or close > self.core_peak:
                    self.core_peak = close
            if self.scalp_qty > 0:
                self.scalp_hold += 1

        if seq < self.warmup_bars or len(self.closes) < WARMUP:
            return []
        if self.cooldown_left > 0:
            self.cooldown_left -= 1
            return []

        orders = []
        mean_short = self._sma_short()
        vol = self._vol_bps()

        # --- exits -----------------------------------------------------------
        if self.core_qty > 0 and self.core_entry:
            gain = (close / self.core_entry - 1.0) * 10000.0
            peak_gain = (self.core_peak / self.core_entry - 1.0) * 10000.0
            giveback = (self.core_peak / close - 1.0) * 10000.0
            crossed_back = self.ema_fast < self.ema_slow
            if (
                gain >= CORE_TP_BPS
                or gain <= CORE_SL_BPS
                or (peak_gain >= CORE_TRAIL_ARM_BPS and giveback >= CORE_TRAIL_GIVEBACK_BPS)
                or crossed_back
                or self.core_hold >= CORE_TIME_STOP
            ):
                order = self._sell(self.core_qty)
                if order:
                    self._last_sell_leg = "core"
                    orders.append(order)
                    return orders
        if self.scalp_qty > 0 and self.scalp_entry:
            gain = (close / self.scalp_entry - 1.0) * 10000.0
            if (
                gain >= SCALP_TP_BPS
                or gain <= SCALP_SL_BPS
                or close >= mean_short
                or self.scalp_hold >= SCALP_TIME_STOP
            ):
                order = self._sell(self.scalp_qty)
                if order:
                    self._last_sell_leg = "scalp"
                    orders.append(order)
                    return orders

        # --- entries ---------------------------------------------------------
        if vol < VOL_MIN_BPS:
            return orders
        crossed_up = (
            self.prev_fast is not None
            and self.prev_slow is not None
            and self.ema_fast > self.ema_slow
            and self.prev_fast <= self.prev_slow
        )
        if self.core_qty == 0 and crossed_up:
            order = self._buy(self.equity * CORE_FRAC, "core")
            if order:
                self.core_entry = close
                self.core_peak = close
                self.core_hold = 0
                orders.append(order)
                return orders
        # scalp: RSI washed out, or a dip below the short average,
        # and only while the slow trend is not falling fast
        slow_falling = (
            len(self.slow_ema_hist) >= 6
            and self.ema_slow < list(self.slow_ema_hist)[0] * 0.9995
        )
        dip_bps = (close / mean_short - 1.0) * 10000.0
        if self.scalp_qty == 0 and not slow_falling and (
            self._rsi() <= RSI_BUY or dip_bps <= DIP_BPS
        ):
            order = self._buy(self.equity * SCALP_FRAC, "scalp")
            if order:
                self.scalp_entry = close
                self.scalp_hold = 0
                orders.append(order)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(
                json.dumps(
                    {"type": "reply", "seq": msg["seq"], "orders": orders},
                    separators=(",", ":"),
                )
                + "\n"
            )
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
