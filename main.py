"""BTC 24h race bot: fast trend capture with reversal entries and dip adds.

Strategy sketch (long only, one symbol):
- Trend state from a fast/slow EMA pair gated by a volatility-scaled band
  and a Kaufman efficiency ratio, so flat chop does not trigger entries.
- Three entry doors: (1) trend breakout to a 20-bar high, (2) a higher-low
  reversal that reclaims the fast EMA after weakness, sized smaller,
  (3) a dip buy inside a confirmed uptrend (pullback from the 48-bar high,
  then a reclaim of the fast EMA) with its own target/stop.
- Positions scale in over three tranches (entry, continuation add, dip or
  late continuation add) toward 97% of equity, each buy capped so its own
  price impact stays near 25 bps of pool depth.
- Exits: hard stop, a volatility-adaptive trailing stop that tightens once
  the trade is well in profit, a profit lock floor, a stale-trade timeout,
  and a one-off 25% scale-out after a large favourable move.
- After a profitable trailing exit, trend re-entries must reclaim the old
  peak (within a small tolerance) for a while; dip entries stay allowed.
  Losing streaks and failed reversal entries trigger longer cooldowns and
  a stricter efficiency gate.

Deterministic: no clock, no network, no files, no randomness. Prices are
read from each batch's bar; orders fill at the next bar's open per the
bars-replay/v1 protocol.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
MAX_SLIP_BPS = 350
MIN_NOTIONAL = 1_000_000  # 1 USDC in quote units

# --- indicator parameters ---
EMA_FAST = 12
EMA_SLOW = 48
BAND_MIN_BPS = 10.0
BAND_VOL_MULT = 1.5
ER_WINDOW = 30
ER_MIN = 0.20
BREAKOUT_WINDOW = 20
VOL_WINDOW = 30
WARM_BARS = 45

# --- sizing ---
ENTRY_FRAC = 0.65        # trend breakout entry
REVERSAL_FRAC = 0.65     # higher-low reversal entry
DIP_FRAC = 0.65          # dip entry inside an uptrend
ADD1_TARGET = 0.85       # equity fraction after continuation add
FULL_TARGET = 0.97       # equity fraction after second add
IMPACT_CAP_BPS = 25      # cap a buy so a/depth stays near this

# --- trend-position exits ---
HARD_STOP_BPS = 120.0
TRAIL_MIN_BPS = 110.0
TRAIL_MAX_BPS = 260.0
TRAIL_VOL_MULT = 30.0
TIGHTEN_AT_BPS = 200.0
TIGHTEN_FACTOR = 0.8
LOCK_AT_BPS = 320.0
LOCK_KEEP_BPS = 220.0
SCALE_OUT_AT_BPS = 400.0
SCALE_OUT_FRAC = 0.25
STALE_BARS = 260

# --- dip-position exits ---
DIP_STOP_BPS = 75.0
DIP_TARGET_BPS = 110.0
DIP_TRAIL_MIN_BPS = 70.0
DIP_TRAIL_MAX_BPS = 160.0
DIP_TRAIL_VOL_MULT = 18.0
DIP_MAX_HOLD = 150
DIP_PULLBACK_BPS = 80.0

# --- adds and guards ---
DIP_ADD_MIN_BPS = 32.0
DIP_ADD_VOL_MULT = 3.0
COOLDOWN_BARS = 8
HARD_COOLDOWN_BARS = 30
STREAK_COOLDOWN_BARS = 120
REVERSAL_COOLDOWN_BARS = 240
PEAK_GUARD_BARS = 240
PEAK_GUARD_TOL_BPS = 15.0


class Bot:
    def __init__(self, state):
        info = state.symbols[SYMBOL]
        self.price_div = 10 ** info["price_scale"]
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.ema_fast_hist = []
        self.ema_slow_hist = []
        self.abs_rets = []
        self.last_bar_t = None
        # position bookkeeping (reconciled against state each batch)
        self.mode = None          # None | "trend" | "dip"
        self.entry_kind = None    # "trend" | "rev" | "dip"
        self.stage = 0            # tranches filled/ordered: 1..3
        self.entry_seq = -1
        self.peak = None
        self.scaled_out = False
        self.pending_exit = None  # (reason, unreal_bps, peak) once a sell is sent
        # risk guards
        self.cooldown_until = -1
        self.hard_cooldown_until = -1
        self.reversal_cooldown_until = -1
        self.loss_streak = 0
        self.guard_peak = None
        self.guard_until = -1

    # ---------- helpers ----------
    def _price(self, state):
        raw = state.close(SYMBOL)
        return None if raw is None else raw / self.price_div

    def _vol_bps(self):
        if not self.abs_rets:
            return 5.0
        window = self.abs_rets[-VOL_WINDOW:]
        return sum(window) / len(window)

    def _efficiency(self):
        if len(self.closes) <= ER_WINDOW:
            return 0.0
        net = abs(self.closes[-1] - self.closes[-1 - ER_WINDOW])
        path = 0.0
        for i in range(len(self.closes) - ER_WINDOW, len(self.closes)):
            path += abs(self.closes[i] - self.closes[i - 1])
        return net / path if path > 0 else 0.0

    def _buy_order(self, state, spend):
        spend = int(spend)
        if spend < MIN_NOTIONAL:
            return None
        spend = min(spend, state.cash, state.weight_room(SYMBOL))
        depth = state.depth_at(SYMBOL)
        if depth:
            spend = min(spend, depth[0] * IMPACT_CAP_BPS // 10_000)
        if spend < MIN_NOTIONAL:
            return None
        return {"side": "buy", "symbol": SYMBOL,
                "notional_quote_units": spend, "max_slippage_bps": MAX_SLIP_BPS}

    def _sell_order(self, qty):
        return {"side": "sell", "symbol": SYMBOL,
                "qty": int(qty), "max_slippage_bps": MAX_SLIP_BPS}

    def _open_position(self, kind, mode, seq, price):
        self.entry_kind = kind
        self.mode = mode
        self.stage = 1
        self.entry_seq = seq
        self.peak = price
        self.scaled_out = False
        self.pending_exit = None

    def _close_position(self, seq):
        reason, unreal_bps, peak = self.pending_exit or ("flat", 0.0, self.peak)
        self.cooldown_until = seq + COOLDOWN_BARS
        if reason in ("hard", "dipstop"):
            self.hard_cooldown_until = seq + HARD_COOLDOWN_BARS
        if reason == "trail" and unreal_bps > 0 and peak:
            self.guard_peak = peak
            self.guard_until = seq + PEAK_GUARD_BARS
        if unreal_bps < 0:
            self.loss_streak += 1
            if self.loss_streak >= 2:
                self.cooldown_until = max(self.cooldown_until, seq + STREAK_COOLDOWN_BARS)
            if self.entry_kind == "rev":
                self.reversal_cooldown_until = seq + REVERSAL_COOLDOWN_BARS
        else:
            self.loss_streak = 0
        self.mode = None
        self.entry_kind = None
        self.stage = 0
        self.peak = None
        self.scaled_out = False
        self.pending_exit = None

    # ---------- main decision ----------
    def on_batch(self, state, batch):
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
                break
        if bar is None or bar["t"] == self.last_bar_t:
            return []
        self.last_bar_t = bar["t"]
        seq = batch["seq"]
        price = int(bar["c"]) / self.price_div

        # indicators
        prev_close = self.closes[-1] if self.closes else None
        self.closes.append(price)
        if prev_close:
            self.abs_rets.append(abs(price / prev_close - 1.0) * 10_000.0)
        af = 2.0 / (EMA_FAST + 1)
        asl = 2.0 / (EMA_SLOW + 1)
        self.ema_fast = price if self.ema_fast is None else af * price + (1 - af) * self.ema_fast
        self.ema_slow = price if self.ema_slow is None else asl * price + (1 - asl) * self.ema_slow
        self.ema_fast_hist.append(self.ema_fast)
        self.ema_slow_hist.append(self.ema_slow)
        ef, es = self.ema_fast, self.ema_slow
        vol = self._vol_bps()
        band = max(BAND_MIN_BPS, BAND_VOL_MULT * vol)
        er = self._efficiency()
        es_rising30 = len(self.ema_slow_hist) > 30 and es > self.ema_slow_hist[-31]
        ef_rising = len(self.ema_fast_hist) > 5 and ef > self.ema_fast_hist[-6]
        trend_up = ef > es * (1 + band / 10_000.0) and price > es and er > ER_MIN
        prior = self.closes[:-1]
        breakout = len(prior) >= 5 and price >= max(prior[-BREAKOUT_WINDOW:])

        holding = state.positions.get(SYMBOL)
        if self.mode is not None and holding is None:
            self._close_position(seq)
            holding = None
        if state.warming_up:
            return []

        if holding is not None and self.mode is not None:
            self.peak = max(self.peak, price)
            value = state.value(SYMBOL, holding.qty)
            unreal_bps = (value / holding.cost - 1.0) * 10_000.0 if holding.cost else 0.0
            held_bars = seq - self.entry_seq
            reason = None
            if self.mode == "dip":
                trail = max(DIP_TRAIL_MIN_BPS, min(DIP_TRAIL_MAX_BPS, DIP_TRAIL_VOL_MULT * vol))
                if unreal_bps < -DIP_STOP_BPS:
                    reason = "dipstop"
                elif unreal_bps >= DIP_TARGET_BPS:
                    reason = "diptarget"
                elif price <= self.peak * (1 - trail / 10_000.0):
                    reason = "diptrail"
                elif held_bars >= DIP_MAX_HOLD:
                    reason = "diptime"
            else:
                trail = max(TRAIL_MIN_BPS, min(TRAIL_MAX_BPS, TRAIL_VOL_MULT * vol))
                if unreal_bps > TIGHTEN_AT_BPS:
                    trail *= TIGHTEN_FACTOR
                if self.scaled_out:
                    trail *= 0.85
                if unreal_bps > LOCK_AT_BPS and holding.qty:
                    # average cost per unit in price terms: cost (USDC) / qty units
                    qty_units = holding.qty / 10 ** state.symbols[SYMBOL]["qty_scale"]
                    avg_cost = (holding.cost / 1_000_000.0) / qty_units if qty_units else price
                    lock_px = avg_cost * (1 + LOCK_KEEP_BPS / 10_000.0)
                    trail = min(trail, max(30.0, (self.peak - lock_px) / self.peak * 10_000.0))
                if unreal_bps < -HARD_STOP_BPS:
                    reason = "hard"
                elif price <= self.peak * (1 - trail / 10_000.0):
                    reason = "trail"
                elif held_bars >= STALE_BARS and unreal_bps < 15.0:
                    reason = "stale"
            if reason:
                self.pending_exit = (reason, unreal_bps, self.peak)
                return [self._sell_order(holding.qty)]
            if self.mode == "trend":
                orders = []
                if not self.scaled_out and unreal_bps >= SCALE_OUT_AT_BPS:
                    sell_qty = int(holding.qty * SCALE_OUT_FRAC)
                    if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= MIN_NOTIONAL:
                        self.scaled_out = True
                        orders.append(self._sell_order(sell_qty))
                if self.stage == 1 and held_bars >= 3 and breakout and trend_up:
                    spend = ADD1_TARGET * state.equity - value
                    order = self._buy_order(state, spend)
                    if order:
                        self.stage = 2
                        orders.append(order)
                elif self.stage == 2 and held_bars >= 20:
                    dip_bps = (self.peak - price) / self.peak * 10_000.0
                    dip_buy = (trend_up and dip_bps >= max(DIP_ADD_MIN_BPS, DIP_ADD_VOL_MULT * vol)
                               and prev_close is not None and price > prev_close and price > ef)
                    cont = breakout and trend_up and held_bars >= 60
                    if dip_buy or cont:
                        spend = FULL_TARGET * state.equity - value
                        order = self._buy_order(state, spend)
                        if order:
                            self.stage = 3
                            orders.append(order)
                return orders
            return []

        # flat: look for an entry
        if self.mode is not None or len(self.closes) < WARM_BARS or seq < self.cooldown_until:
            return []
        if self.loss_streak >= 2:
            er_need = ER_MIN + 0.25
        elif seq < self.hard_cooldown_until:
            er_need = ER_MIN + 0.15
        else:
            er_need = ER_MIN
        guarded = (self.guard_peak is not None and seq <= self.guard_until
                   and price < self.guard_peak * (1 - PEAK_GUARD_TOL_BPS / 10_000.0))
        hi48 = max(prior[-48:]) if len(prior) >= 10 else None
        pullback = (hi48 - price) / hi48 * 10_000.0 if hi48 else 0.0
        dip_signal = (price > es and ef > es * (1 + band / 10_000.0) and es_rising30
                      and pullback >= DIP_PULLBACK_BPS and price > ef
                      and prev_close is not None and price > prev_close and er > 0.10)
        rev_signal = False
        if len(self.closes) >= 25:
            lo_recent = min(self.closes[-13:])
            lo_prior = min(self.closes[-25:-13])
            hi12 = max(prior[-12:])
            rev_signal = (lo_recent > lo_prior and price > ef and ef_rising
                          and price >= hi12 and er > 0.12 and price < es * (1 + 150.0 / 10_000.0))
        if trend_up and breakout and er > er_need and not guarded and price > es * (1 + band / 10_000.0):
            order = self._buy_order(state, ENTRY_FRAC * state.equity)
            if order:
                self._open_position("trend", "trend", seq, price)
                return [order]
        elif dip_signal and seq >= self.hard_cooldown_until:
            order = self._buy_order(state, DIP_FRAC * state.equity)
            if order:
                self._open_position("dip", "dip", seq, price)
                return [order]
        elif rev_signal and not guarded and seq >= self.hard_cooldown_until and seq >= self.reversal_cooldown_until:
            order = self._buy_order(state, REVERSAL_FRAC * state.equity)
            if order:
                self._open_position("rev", "trend", seq, price)
                return [order]
        return []


_bot = None


def on_hello(state):
    global _bot
    _bot = Bot(state)


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
