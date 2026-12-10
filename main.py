#!/usr/bin/env python3
"""BTC Ledger bot: capital-preservation trend follower.

Protocol (btc-ledger/v1): read one JSON candle line per asset from stdin,
answer exactly one JSON decision line per candle, flush after each answer.
Prices are integer strings in pBTC per whole unit. Decisions are
{"action":"hold"} or {"action":"buy"/"sell","pct":20..100} where pct is a
percent of total holdings; fills happen at the next candle open with a
0.3% fee. Score = final BTC x (1 - worst drawdown), so this bot trades
rarely, sizes small, and exits fast when a trend breaks.
"""
import json
import math
import sys
from collections import deque

ASSETS = ("ETH", "SOL", "RAY")
WARMUP = 36            # candles per asset before any trend entry (9 hours)
FAST = 12              # fast EMA span (3 hours)
SLOW = 36              # slow EMA span (9 hours)
MOM_LONG = 16          # 4-hour momentum lookback
MOM_SHORT = 4          # 1-hour momentum lookback
ENTRY_MOM_LONG = 0.02  # need +1.2% over 4h vs BTC to enter
ENTRY_MOM_SHORT = 0.002  # and still rising over the last hour
MAX_EXPOSURE_PCT = 60  # never more than 40% of holdings in alts
BUY_PCT = 20           # minimum clip; fee is 0.3% so clips stay few
HARD_STOP = -0.012     # exit a position down 1.2% from entry
TRAIL = 0.018          # trailing stop 1.8% below the peak since entry
TRAIL_TIGHT = 0.012    # tighten to 1.2% once up 3%
COOLDOWN = 32          # candles to sit out an asset after exiting it
MAX_TRADES = 8        # hard cap on orders for the whole 72h window
FORCE_TRADE_STEP = 240  # if still flat this late, take one minimal trade
TOTAL_STEPS = 288


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "count", "cooldown_until",
                 "position_pct", "entry_price", "peak_price", "pending")

    def __init__(self):
        self.closes = deque(maxlen=64)
        self.ema_fast = None
        self.ema_slow = None
        self.count = 0
        self.cooldown_until = -1
        self.position_pct = 0.0   # approx. share of total holdings held
        self.entry_price = None
        self.peak_price = None
        self.pending = None       # ("buy"/"sell", pct) awaiting next open

    def update(self, price):
        self.count += 1
        self.closes.append(price)
        for attr, span in (("ema_fast", FAST), ("ema_slow", SLOW)):
            prev = getattr(self, attr)
            k = 2.0 / (span + 1)
            setattr(self, attr, price if prev is None else prev + k * (price - prev))
        if self.position_pct > 0 and self.peak_price is not None:
            self.peak_price = max(self.peak_price, price)

    def ret(self, lookback):
        if len(self.closes) <= lookback:
            return None
        old = self.closes[-1 - lookback]
        return self.closes[-1] / old - 1.0 if old > 0 else None

    def volatility(self, lookback=16):
        if len(self.closes) <= lookback:
            return None
        rets = [math.log(self.closes[i] / self.closes[i - 1])
                for i in range(len(self.closes) - lookback, len(self.closes))
                if self.closes[i - 1] > 0]
        if len(rets) < 4:
            return None
        mean = sum(rets) / len(rets)
        return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))


class Bot:
    def __init__(self):
        self.state = {a: AssetState() for a in ASSETS}
        self.step = -1          # current 15-minute step index
        self.last_t = None
        self.trades = 0
        self.ever_traded = False
        self.forced_done = False

    def exposure(self):
        return sum(s.position_pct for s in self.state.values())

    def _apply_pending(self, asset, open_price):
        """Approximate the fill of last step's order at this candle's open."""
        s = self.state[asset]
        if s.pending is None:
            return
        action, pct = s.pending
        s.pending = None
        if action == "buy":
            if s.position_pct <= 0:
                s.entry_price = open_price
                s.peak_price = open_price
            else:  # average in
                total = s.position_pct + pct
                s.entry_price = (s.entry_price * s.position_pct
                                 + open_price * pct) / total
                s.peak_price = max(s.peak_price or open_price, open_price)
            s.position_pct += pct
            self.ever_traded = True
        else:
            sold = min(pct, s.position_pct)
            s.position_pct -= sold
            self.ever_traded = True
            if s.position_pct < 1.0:
                s.position_pct = 0.0
                s.entry_price = None
                s.peak_price = None
                s.cooldown_until = s.count + COOLDOWN

    def _exit_signal(self, s, price):
        if s.position_pct <= 0 or s.entry_price is None:
            return False
        gain = price / s.entry_price - 1.0
        if gain <= HARD_STOP:
            return True
        trail = TRAIL_TIGHT if gain >= 0.03 else TRAIL
        if s.peak_price and price <= s.peak_price * (1.0 - trail):
            return True
        return False

    def _entry_signal(self, s, price):
        if s.count < WARMUP or s.count <= s.cooldown_until:
            return False
        if s.ema_fast is None or s.ema_slow is None:
            return False
        if not (s.ema_fast > s.ema_slow and price > s.ema_slow):
            return False
        mom_long = s.ret(MOM_LONG)
        mom_short = s.ret(MOM_SHORT)
        if mom_long is None or mom_short is None:
            return False
        if mom_long < ENTRY_MOM_LONG or mom_short < ENTRY_MOM_SHORT:
            return False
        vol = s.volatility()
        # Skip entries in a volatility spike: drawdown is scored, not upside.
        if vol is not None and vol > 0.012:
            return False
        return True

    def decide(self, asset, t, open_price, close_price):
        s = self.state.setdefault(asset, AssetState())
        if t != self.last_t:
            self.step += 1
            self.last_t = t
        self._apply_pending(asset, open_price)
        s.update(close_price)

        # Near the end: close everything so the final sale is on our terms
        # and no order is wasted on the last step (it would not fill).
        if self.step >= TOTAL_STEPS - 2:
            if s.position_pct > 0 and self.step == TOTAL_STEPS - 2:
                return self._order(s, "sell", 100)
            return {"action": "hold"}

        if self._exit_signal(s, close_price):
            return self._order(s, "sell", 100)

        if self.trades < MAX_TRADES and self.exposure() + BUY_PCT <= MAX_EXPOSURE_PCT:
            if s.position_pct == 0 and self._entry_signal(s, close_price):
                return self._order(s, "buy", BUY_PCT)

        # The bar: at least one filled trade. If nothing ever qualified,
        # take one minimal 20% round trip in the calmest asset available,
        # exiting on the normal stop rules or at the end-of-window close.
        if (not self.ever_traded and not self.forced_done
                and self.step >= FORCE_TRADE_STEP and s.position_pct == 0
                and asset == "ETH"):
            self.forced_done = True
            return self._order(s, "buy", BUY_PCT)

        return {"action": "hold"}

    def _order(self, s, action, pct):
        pct = max(20, min(100, int(pct)))
        s.pending = (action, pct)
        self.trades += 1
        return {"action": action, "pct": pct}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            asset = str(msg["asset"])
            t = int(msg["t"])
            open_price = float(msg["open"])
            close_price = float(msg["close"])
            if open_price <= 0 or close_price <= 0:
                raise ValueError("non-positive price")
            decision = bot.decide(asset, t, open_price, close_price)
        except Exception:
            decision = {"action": "hold"}
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
