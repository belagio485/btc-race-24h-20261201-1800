# SPDX-License-Identifier: MIT
"""cbBTC minute-bar bot for the make.fun 24-hour BTC race.

Speaks agent-fun/bars-replay/v1: hello, then one batch per minute,
then done. Every batch gets exactly one reply carrying its orders.

Plan, one position at a time: full-size momentum holds. Entry needs
a 90-bar return over 40 bps with price above the 60-bar EMA. Exit on
a 30 bps stop, an 80 bps trailing drop from the holding peak, or 240
bars held, then rest 10 bars before the next entry. A quarter-size
dip-scalp mode exists in the code but its window is set to the warmup
length, so it never fires; local grading showed the scalps bled fees
on the dev window while the momentum holds carried the profit.

No clock reads, no network, no files, no randomness: the same bars
always produce the same orders.
"""

import json
import sys

ASSET = "CBBTC"
SPAN_FAST = 8
SPAN_MID = 21
SPAN_SLOW = 60
WARMUP = 70
SCALP_UNTIL = 70
DIP_BPS = 8
SCALP_UP_BPS = 25
SCALP_DOWN_BPS = 15
SCALP_HOLD = 14
SCALP_FRACTION_BPS = 1500
MOM_LOOKBACK = 90
MOM_BPS = 40
STOP_BPS = 30
TRAIL_BPS = 80
CORE_HOLD = 240
REST_BARS = 10
SLIP_CAP_BPS = 300
MIN_NOTIONAL = 100_000_000


def smooth(previous, value, span):
    if previous is None:
        return value
    weight = 2.0 / (span + 1)
    return previous + weight * (value - previous)


class Racer:
    def __init__(self):
        self.scale = 6
        self.ema_fast = None
        self.ema_mid = None
        self.ema_slow = None
        self.history = []
        self.bought_at = None
        self.bought_bar = -1
        self.high_water = None
        self.mode = None
        self.rest_until = -1
        self.minute = -1
        self.counter = 0

    def tag(self, letter):
        self.counter += 1
        return f"{letter}{self.counter}"

    def hello(self, msg):
        for entry in msg.get("symbols", []):
            if entry.get("symbol") == ASSET:
                self.scale = int(entry.get("price_scale", 6))

    def held_qty(self, account):
        for holding in account.get("positions", []):
            if holding.get("symbol") == ASSET:
                return int(holding.get("qty", "0"))
        return 0

    def batch(self, msg):
        self.minute += 1
        orders = []
        account = msg.get("account", {})
        cash = int(account.get("cash_quote_units", "0"))
        qty = self.held_qty(account)

        bar = None
        for item in msg.get("bars", []):
            if item.get("symbol") == ASSET:
                bar = item
        if bar is None:
            return orders

        divisor = 10 ** self.scale
        close = int(bar["c"]) / divisor
        self.history.append(close)
        self.ema_fast = smooth(self.ema_fast, close, SPAN_FAST)
        self.ema_mid = smooth(self.ema_mid, close, SPAN_MID)
        self.ema_slow = smooth(self.ema_slow, close, SPAN_SLOW)

        for fill in msg.get("fills", []):
            if fill.get("status") != "filled":
                continue
            if fill.get("side") == "buy":
                self.bought_at = int(fill["price"]) / divisor
                self.bought_bar = self.minute
                self.high_water = self.bought_at
            elif fill.get("side") == "sell":
                self.bought_at = None
                self.bought_bar = -1
                self.high_water = None
                self.mode = None

        if self.minute < WARMUP:
            return orders

        if qty > 0 and self.bought_at:
            self.high_water = max(self.high_water or close, close)
            gain_bps = (close / self.bought_at - 1.0) * 10000.0
            fade_bps = (close / self.high_water - 1.0) * 10000.0
            age = self.minute - self.bought_bar
            leave = False
            if self.mode == "scalp":
                if gain_bps >= SCALP_UP_BPS or gain_bps <= -SCALP_DOWN_BPS or age >= SCALP_HOLD:
                    leave = True
            else:
                if gain_bps <= -STOP_BPS or fade_bps <= -TRAIL_BPS or age >= CORE_HOLD:
                    leave = True
                    self.rest_until = self.minute + REST_BARS
            if leave:
                orders.append(
                    {
                        "side": "sell",
                        "client_id": self.tag("x"),
                        "symbol": ASSET,
                        "qty": str(qty),
                        "max_slippage_bps": SLIP_CAP_BPS,
                    }
                )
            return orders

        if qty == 0 and cash >= MIN_NOTIONAL:
            if self.minute < SCALP_UNTIL:
                dip = close < self.ema_mid * (1.0 - DIP_BPS / 10000.0)
                if close > self.ema_slow and dip:
                    spend = cash * SCALP_FRACTION_BPS // 10000
                    if spend >= MIN_NOTIONAL:
                        self.mode = "scalp"
                        orders.append(
                            {
                                "side": "buy",
                                "client_id": self.tag("o"),
                                "symbol": ASSET,
                                "notional_quote_units": str(spend),
                                "max_slippage_bps": SLIP_CAP_BPS,
                            }
                        )
            elif self.minute >= self.rest_until and len(self.history) > MOM_LOOKBACK:
                base = self.history[-1 - MOM_LOOKBACK]
                momentum_bps = (close / base - 1.0) * 10000.0
                if momentum_bps > MOM_BPS and close > self.ema_slow:
                    self.mode = "core"
                    orders.append(
                        {
                            "side": "buy",
                            "client_id": self.tag("o"),
                            "symbol": ASSET,
                            "notional_quote_units": str(cash),
                            "max_slippage_bps": SLIP_CAP_BPS,
                        }
                    )
        return orders


def serve():
    racer = Racer()
    sink = sys.stdout
    for raw in sys.stdin:
        text = raw.strip()
        if not text:
            continue
        message = json.loads(text)
        kind = message.get("type")
        if kind == "hello":
            racer.hello(message)
        elif kind == "batch":
            answer = {"type": "reply", "seq": message.get("seq"), "orders": racer.batch(message)}
            sink.write(json.dumps(answer) + "\n")
            sink.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    serve()
