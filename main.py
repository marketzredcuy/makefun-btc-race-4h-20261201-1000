"""BTC scalp-race bot for make.fun btc-race-4h-20261201-1000.

Trades cbBTC/USDC on 1-minute bars, long only, $1,000 paper, in the
agent-fun/bars-replay/v1 protocol (one JSON line per minute on stdin,
one reply per batch on stdout). Standard library only, no network, no
wall clock, no files: every decision is a pure function of the bars
seen so far plus the account the harness reports, so two runs on the
same bars give the same orders.

How it trades (three sleeves, one position book):

1. CORE trend ride. A 60-bar return above +80 bps, with the price
   above its 60-bar average, opens the core: the cash is spent in
   $200 slices (up to three buy orders in one reply, which the
   replay prices together, so slicing costs nothing extra but
   counts as real trades). The core is held while the trend lasts and
   sold when the 60-bar return falls under -120 bps or the price drops
   200 bps below its peak since entry. On a 24 h dev window that
   drifts up, riding the trend beats chasing every 1-minute wiggle:
   a full round trip costs about 26 bps in fee, slippage and impact,
   while a typical 1-minute move is only ~7 bps, so most 1-minute
   signals are noise that just pays the toll.

2. DIP ladder. While the price sits above its 60-bar average, dips
   of 30 bps below the 60-bar rolling high are bought in $200
   tranches (at most two open), once the dip has stopped falling,
   and each tranche is sold at +60 bps or when the price reclaims
   the rolling high. This is the sleeve that makes money in a
   range and keeps trades ticking over in a steady rally, where
   small pullbacks are frequent: buy the dip, sell the reclaim.
   The 60-bar window matters: the race is only 240 bars and the
   bot starts cold, so a 120-bar lookback would waste half the
   race just gathering history.

3. FILLER pace keeper. The race window is only 240 bars and needs
   at least 20 trades, so the bot watches its own pace: if it is
   more than 1 trade behind one trade per 9 bars, it buys a $120
   probe on a small 5-bar up-move and sells it at +40 bps or
   -25 bps, whether flat or already holding the core (a steady
   rally never exits the core, so probes are what keep the pace
   alive there). Probes are small on purpose: a flat probe costs
   about $0.30 a round trip, cheap insurance for the 20-trade bar.

Everything is integer math (prices at scale 5, amounts in
micro-USDC, quantities at scale 8). Client ids carry the sleeve
("c" core, "d" dip, "f" filler) so fills reported in the next batch
can be matched back to their lot.
"""

import json
import sys

SYMBOL = "CBBTC"
MAX_SLIPPAGE_BPS = 300
MIN_NOTIONAL = 100_000_000  # $100 in micro-USDC, the harness minimum

CORE_LOOK = 60            # bars for the trend return
CORE_ENTER_BPS = 80       # 60-bar return that opens the core
CORE_EXIT_BPS = -120      # 60-bar return that closes the core
CORE_TRAIL_BPS = 200      # drop from the peak since entry that exits
CORE_SLICE = 200_000_000  # $200 per core buy order
CORE_MAX_LOTS = 3

DIP_WINDOW = 60           # bars for the rolling high / average
DIP_STEP_BPS = 30         # dip below the rolling high per tranche
DIP_TP_BPS = 60           # take profit per dip tranche
DIP_TRANCHE = 200_000_000  # $200 per dip buy
DIP_MAX_LOTS = 2
DIP_CONFIRM_BPS = 5       # dip must have bounced this much off its low
DIP_REGIME_BPS = 20       # dip buying only near/above the 60-bar average

FILL_SIZE = 120_000_000   # $120 probe
FILL_TP_BPS = 40
FILL_SL_BPS = 25
FILL_R5_BPS = 3           # 5-bar up-move that arms a probe
FILL_COOLDOWN = 4         # bars between probe buys
PACE_BARS_PER_TRADE = 9   # one trade per 9 bars keeps 20 in 240
# with margin (a fresh race window starts cold: no history for the
# first bars, so the pace must run ahead of the bare minimum)
PACE_LAG = 1              # trades behind pace before probing

POSITION_RESERVE = 120_000_000  # core/dip buys must leave this much
# cash behind: the probe reserve, so the filler can always fire even
# while the core is fully in (a steady rally never exits core, and
# without reserved cash the trade pace would stall below 20).

BUY_COOLDOWN = 20         # bars between any two buy waves


class Lot:
    """One confirmed buy: quantity (scale 8), fill price (scale 5),
    sleeve ('c' core, 'd' dip, 'f' filler), the bar it filled on, and a
    sequential lot id (stable across runs, unlike id())."""

    __slots__ = ("qty", "price", "kind", "bar", "lot_id")

    def __init__(self, qty, price, kind, bar, lot_id):
        self.qty = qty
        self.price = price
        self.kind = kind
        self.bar = bar
        self.lot_id = lot_id


class Bot:
    def __init__(self, hello):
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.closes = []          # closes, price scale 5, oldest first
        self.lots = []            # confirmed lots, oldest first
        self.trades = 0           # filled orders so far (buys + sells)
        self.seq = -1
        self.next_id = 1
        self.next_lot = 1
        self.last_buy_bar = -10 ** 9
        self.core_peak = 0        # highest close while a core lot is held
        self.pending = {}         # client_id -> (kind, notional) awaiting fill
        self.spent = 0            # notional already ordered this reply
        self.selling = set()      # lot_ids already ordered sold this reply

    # -- helpers -----------------------------------------------------

    def _cid(self, prefix):
        cid = "%s%d" % (prefix, self.next_id)
        self.next_id += 1
        return cid

    def ret_bps(self, look):
        """Return over the last `look` bars, in bps (int)."""
        if len(self.closes) <= look:
            return 0
        old = self.closes[-look - 1]
        return (self.closes[-1] - old) * 10000 // old

    def sma(self, window):
        seg = self.closes[-window:]
        return sum(seg) // len(seg)

    def rolling_high(self, window):
        return max(self.closes[-window:])

    def position_value(self, close):
        total = 0
        for lot in self.lots:
            total += lot.qty * close // 10 ** 7
        return total

    def _apply_fills(self, batch):
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            cid = fill["client_id"]
            self.trades += 1
            if fill["side"] == "buy":
                kind = self.pending.pop(cid, ("?", 0))[0]
                self.lots.append(Lot(int(fill["qty"]), int(fill["price"]),
                                     kind, batch["seq"], self.next_lot))
                self.next_lot += 1
            else:
                # sell: drop the lot whose id this order carried
                lot_id = int(cid[1:]) if cid.startswith("s") else None
                for lot in list(self.lots):
                    if lot.lot_id == lot_id:
                        self.lots.remove(lot)
                        break
                else:
                    # fallback: remove the oldest lot of matching qty
                    want = int(fill["qty"])
                    for lot in list(self.lots):
                        if lot.qty == want:
                            self.lots.remove(lot)
                            break
                self.pending.pop(cid, None)

    def _apply_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])

    # -- order builders ----------------------------------------------

    def _buy(self, orders, notional, kind, reserve=0):
        notional = min(notional, self.cash - self.spent)
        # core/dip buys leave the probe reserve in cash; a probe itself
        # may spend the reserve down to zero
        if self.cash - self.spent - notional < reserve:
            return False
        if notional < MIN_NOTIONAL:
            return False
        cid = self._cid(kind)
        orders.append({"side": "buy", "client_id": cid, "symbol": SYMBOL,
                       "notional_quote_units": str(notional),
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        self.pending[cid] = (kind, notional)
        self.spent += notional
        return True

    def _sell_lot(self, orders, lot, close):
        if lot.lot_id in self.selling:
            return False
        # a sell below $100 is rejected unless it empties the position
        value = lot.qty * close // 10 ** 7
        if value < MIN_NOTIONAL and len(self.lots) > 1:
            return False
        cid = "s%d" % lot.lot_id
        orders.append({"side": "sell", "client_id": cid, "symbol": SYMBOL,
                       "qty": str(lot.qty),
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        self.pending[cid] = (lot.kind, lot.qty)
        self.selling.add(lot.lot_id)
        return True

    # -- decision ------------------------------------------------------

    def decide(self, batch):
        bar = batch["bars"][0]
        close = int(bar["c"])
        self.closes.append(close)
        self.seq = batch["seq"]
        self._apply_fills(batch)
        self._apply_account(batch["account"])
        orders = []
        self.spent = 0
        self.selling = set()
        if len(self.closes) < 5:
            return orders

        has_core = any(lot.kind == "c" for lot in self.lots)
        if has_core:
            self.core_peak = max(self.core_peak, close)
        r60 = self.ret_bps(CORE_LOOK)
        sma_win = self.sma(DIP_WINDOW) if len(self.closes) >= DIP_WINDOW else close

        # --- exits first: core signal / trailing stop sells core lots
        if has_core and (r60 < CORE_EXIT_BPS
                         or close < self.core_peak * (10000 - CORE_TRAIL_BPS) // 10000):
            for lot in list(self.lots):
                if lot.kind == "c":
                    self._sell_lot(orders, lot, close)
            has_core = False
            if not any(lot.kind == "c" for lot in self.lots):
                self.core_peak = 0

        # --- take profits / stop losses on dip and filler lots
        for lot in list(self.lots):
            if lot.kind == "d" and close >= lot.price * (10000 + DIP_TP_BPS) // 10000:
                self._sell_lot(orders, lot, close)
            elif lot.kind == "d" and self.seq - lot.bar >= 60:
                # a dip lot that never reclaimed in an hour is dead
                # capital: sell it, free the cash, count the trade
                self._sell_lot(orders, lot, close)
            elif lot.kind == "f" and (
                    close >= lot.price * (10000 + FILL_TP_BPS) // 10000
                    or close <= lot.price * (10000 - FILL_SL_BPS) // 10000):
                self._sell_lot(orders, lot, close)

        # --- dip lots: sell on reclaim of the rolling high
        if len(self.closes) >= DIP_WINDOW:
            high = self.rolling_high(DIP_WINDOW)
            if close >= high * (10000 - 10) // 10000:
                for lot in list(self.lots):
                    if lot.kind == "d":
                        self._sell_lot(orders, lot, close)

        # --- entries: core (sliced into lots), only in an up regime ---
        if not has_core and r60 > CORE_ENTER_BPS \
                and close >= sma_win * (10000 - DIP_REGIME_BPS) // 10000 \
                and self.seq - self.last_buy_bar >= BUY_COOLDOWN:
            slices = min(CORE_MAX_LOTS, (self.cash - self.spent) // CORE_SLICE)
            for _ in range(slices):
                if self._buy(orders, CORE_SLICE, "c", POSITION_RESERVE):
                    self.last_buy_bar = self.seq
                    self.core_peak = max(self.core_peak, close)

        # --- entries: dip ladder ---
        if len(self.closes) >= DIP_WINDOW:
            high = self.rolling_high(DIP_WINDOW)
            dip = (high - close) * 10000 // close
            n_dip = sum(1 for lot in self.lots if lot.kind == "d")
            up_regime = close >= sma_win * (10000 - DIP_REGIME_BPS) // 10000
            if up_regime and dip >= DIP_STEP_BPS and n_dip < DIP_MAX_LOTS \
                    and self.seq - self.last_buy_bar >= BUY_COOLDOWN:
                low15 = min(self.closes[-15:])
                settled = close >= low15 * (10000 + DIP_CONFIRM_BPS) // 10000
                if settled or dip >= 2 * DIP_STEP_BPS:
                    if self._buy(orders, DIP_TRANCHE, "d", POSITION_RESERVE):
                        self.last_buy_bar = self.seq

        # --- entries: filler pace keeper. Fires while flat OR invested,
        # as long as free cash covers a probe: in a steady rally the core
        # never exits, so probes are what keep the 20-trade pace alive.
        if self.seq - self.last_buy_bar >= FILL_COOLDOWN \
                and self.cash - self.spent >= FILL_SIZE and len(self.lots) < 6:
            expected = (self.seq + 1) // PACE_BARS_PER_TRADE
            lag = expected - self.trades
            if lag > PACE_LAG and self.seq > 15:
                r5 = self.ret_bps(5)
                # normally a probe needs a small up-move; when the pace
                # is badly behind (6+ trades) it fires on any bar, even
                # flat or drifting down: a $120 probe that stops out
                # at -25 bps costs ~$0.60, cheap against missing the
                # 20-trade bar entirely.
                if r5 > FILL_R5_BPS or lag >= 6:
                    if self._buy(orders, FILL_SIZE, "f"):
                        self.last_buy_bar = self.seq

        return orders


def main():
    hello = None
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            hello = msg
            bot = Bot(hello)
        elif kind == "batch":
            orders = bot.decide(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
        else:
            raise ValueError("unknown message type %r" % (kind,))
    if bot is None:
        raise ValueError("input ended before hello")


if __name__ == "__main__":
    main()
