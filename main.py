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

Race-window hardening:
- Bookkeeping is fill-aware. Every order carries a client_id and its
  intended state change (open, add stage, scale-out, exit bookkeeping)
  is applied only when that order's fill arrives in the next batch. A
  rejected order consumes no stage, lock, streak or cooldown, and its
  signal is re-evaluated on the next bar.
- A scale-out and an add never share a reply; the add waits a bar.
- The reversal door also requires price within 1% under the slow EMA,
  so it does not catch a knife far below the trend.
- If no trade has filled by bar 1200 of the window, one small
  trend-aligned long (25% of equity, normal hard stop) is taken so the
  entry meets the one-trade guardrail; near bar 1360 it is taken
  regardless of alignment.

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
REVERSAL_FRAC = 0.45     # higher-low reversal entry (smaller: counter-trend risk)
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

# --- zero-trade guard (race guardrail needs at least one filled trade) ---
FALLBACK_BAR = 1200        # scored bar index: start looking for a fallback trade
FALLBACK_FORCE_BAR = 1360  # scored bar index: take it even without trend alignment
FALLBACK_FRAC = 0.25       # equity fraction for the fallback trade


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
        # fill-aware bookkeeping: orders sent last bar, keyed by client_id.
        # State changes (stage, scaled_out, streaks, cooldowns) are applied
        # only when the fill for that client_id arrives in the next batch;
        # a rejected order changes nothing and its signal is re-evaluated.
        self.pending = {}
        self._cid_counter = 0
        self.trades_filled = 0    # filled buys so far (zero-trade guard)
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

    def _next_cid(self):
        self._cid_counter += 1
        return f"b{self._cid_counter}"

    def _buy_order(self, state, spend, cid):
        spend = int(spend)
        if spend < MIN_NOTIONAL:
            return None
        spend = min(spend, state.cash, state.weight_room(SYMBOL))
        depth = state.depth_at(SYMBOL)
        if depth:
            spend = min(spend, depth[0] * IMPACT_CAP_BPS // 10_000)
        if spend < MIN_NOTIONAL:
            return None
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": spend, "max_slippage_bps": MAX_SLIP_BPS}

    def _sell_order(self, qty, cid):
        return {"side": "sell", "client_id": cid, "symbol": SYMBOL,
                "qty": int(qty), "max_slippage_bps": MAX_SLIP_BPS}

    def _apply_pending(self, pend, filled, seq):
        """Apply (or drop) one pending order's state change after its fill."""
        kind = pend["kind"]
        if kind == "entry":
            if filled:
                # keep the decision bar/price so held-bar gates and the peak
                # behave exactly as they did when every order filled
                self._open_position(pend["entry_kind"], pend["mode"], pend["seq"], pend["price"])
                self.trades_filled += 1
        elif kind == "add":
            if filled:
                self.stage = pend["target_stage"]
                self.trades_filled += 1
        elif kind == "scale_out":
            if filled:
                self.scaled_out = True
        elif kind == "exit":
            if filled:
                self._close_position(seq)
            else:
                self.pending_exit = None

    def _process_fills(self, state, batch):
        """Resolve last bar's pending orders from this batch's fills.

        A fill confirms the state change recorded when the order was sent.
        A rejection drops it: no stage, lock, streak or cooldown is consumed,
        and the decision code below re-evaluates the signal on fresh data.
        If a pending client_id is missing from the fills (the protocol
        reports every order in the next batch, so this is only a safety
        net), fall back to what the account shows.
        """
        if not self.pending:
            return
        seq = batch["seq"]
        fills = {f.get("client_id"): f for f in batch.get("fills", [])}
        holding = state.positions.get(SYMBOL)
        for cid, pend in list(self.pending.items()):
            fill = fills.get(cid)
            if fill is not None:
                self._apply_pending(pend, fill.get("status") == "filled", seq)
            elif pend["kind"] == "entry":
                self._apply_pending(pend, holding is not None, seq)
            elif pend["kind"] == "add":
                self._apply_pending(pend, holding is not None and holding.qty > pend["qty_before"], seq)
            elif pend["kind"] == "scale_out":
                self._apply_pending(pend, holding is not None and holding.qty < pend["qty_before"], seq)
            elif pend["kind"] == "exit":
                self._apply_pending(pend, holding is None, seq)
            del self.pending[cid]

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
        # fills first: last bar's orders settle at this bar's open, and their
        # outcome decides the bookkeeping before any new decision. This runs
        # even when this batch carries no CBBTC bar.
        self._process_fills(state, batch)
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
        elif holding is not None and self.mode is None:
            # safety net: a position exists but no fill opened it in our
            # books (a fill record we somehow missed). Adopt it as a plain
            # trend position so exits still guard it.
            self._open_position("trend", "trend", seq, price)
            self.trades_filled = max(self.trades_filled, 1)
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
                cid = self._next_cid()
                self.pending[cid] = {"kind": "exit"}
                return [self._sell_order(holding.qty, cid)]
            if self.mode == "trend":
                orders = []
                scaled_this_bar = False
                if not self.scaled_out and unreal_bps >= SCALE_OUT_AT_BPS:
                    sell_qty = int(holding.qty * SCALE_OUT_FRAC)
                    if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= MIN_NOTIONAL:
                        cid = self._next_cid()
                        self.pending[cid] = {"kind": "scale_out", "qty_before": holding.qty}
                        orders.append(self._sell_order(sell_qty, cid))
                        scaled_this_bar = True
                # never add on the same bar as a scale-out: the sell and the
                # buy would fight each other at the same open (and the buy
                # cannot spend the sell's proceeds anyway). The add signal
                # is simply re-evaluated next bar. Fallback positions stay
                # small by design, so they never add either.
                if scaled_this_bar or self.entry_kind == "fallback":
                    return orders
                if self.stage == 1 and held_bars >= 3 and breakout and trend_up:
                    spend = ADD1_TARGET * state.equity - value
                    cid = self._next_cid()
                    order = self._buy_order(state, spend, cid)
                    if order:
                        self.pending[cid] = {"kind": "add", "target_stage": 2, "qty_before": holding.qty}
                        orders.append(order)
                elif self.stage == 2 and held_bars >= 20:
                    dip_bps = (self.peak - price) / self.peak * 10_000.0
                    dip_buy = (trend_up and dip_bps >= max(DIP_ADD_MIN_BPS, DIP_ADD_VOL_MULT * vol)
                               and prev_close is not None and price > prev_close and price > ef)
                    cont = breakout and trend_up and held_bars >= 60
                    if dip_buy or cont:
                        spend = FULL_TARGET * state.equity - value
                        cid = self._next_cid()
                        order = self._buy_order(state, spend, cid)
                        if order:
                            self.pending[cid] = {"kind": "add", "target_stage": 3, "qty_before": holding.qty}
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
            # the lower bound keeps the reversal door from catching a knife
            # far below the slow trend: price must sit within 1% under the
            # slow EMA (or above it, up to the existing +150 bps cap)
            rev_signal = (lo_recent > lo_prior and price > ef and ef_rising
                          and price >= hi12 and er > 0.12 and price < es * (1 + 150.0 / 10_000.0)
                          and price > es * 0.99)
        # entries register a pending order only: the position opens in the
        # books when the fill arrives next batch. A rejected entry leaves
        # no cooldown and no streak change, and the signal is re-evaluated
        # on the next bar.
        if trend_up and breakout and er > er_need and not guarded and price > es * (1 + band / 10_000.0):
            cid = self._next_cid()
            order = self._buy_order(state, ENTRY_FRAC * state.equity, cid)
            if order:
                self.pending[cid] = {"kind": "entry", "entry_kind": "trend", "mode": "trend",
                                     "seq": seq, "price": price}
                return [order]
        elif dip_signal and seq >= self.hard_cooldown_until:
            cid = self._next_cid()
            order = self._buy_order(state, DIP_FRAC * state.equity, cid)
            if order:
                self.pending[cid] = {"kind": "entry", "entry_kind": "dip", "mode": "dip",
                                     "seq": seq, "price": price}
                return [order]
        elif rev_signal and not guarded and seq >= self.hard_cooldown_until and seq >= self.reversal_cooldown_until:
            cid = self._next_cid()
            order = self._buy_order(state, REVERSAL_FRAC * state.equity, cid)
            if order:
                self.pending[cid] = {"kind": "entry", "entry_kind": "rev", "mode": "trend",
                                     "seq": seq, "price": price}
                return [order]
        elif self.trades_filled == 0:
            # zero-trade guard: the race guardrail needs at least one filled
            # trade. Late in the window with none filled, take one small
            # long aligned with the trend (fast EMA above slow, price above
            # fast); near the very end, take it regardless so the entry
            # still qualifies. It runs as a normal trend position, so the
            # usual hard stop and trailing exits guard it, but it never
            # adds. On any window where a normal entry filled earlier this
            # branch is unreachable.
            bar_index = seq - state.warmup_bars
            trend_aligned = ef > es and price > ef
            if bar_index >= FALLBACK_BAR and (trend_aligned or bar_index >= FALLBACK_FORCE_BAR):
                cid = self._next_cid()
                order = self._buy_order(state, FALLBACK_FRAC * state.equity, cid)
                if order:
                    self.pending[cid] = {"kind": "entry", "entry_kind": "fallback", "mode": "trend",
                                         "seq": seq, "price": price}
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
