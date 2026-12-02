"""Dip-scale bot for the stocks race (NVDAx, QQQx, SPYx, TSLAx).

Idea, from the dev window: every house bot that trades often loses money
(momentum -$36, ema-cross -$65, rsi-bollinger -$32, adx-momentum -$55 on dev),
while buy-and-hold makes only +$1.96 with 4 trades. The window is choppy with
a slow upward drift, so the edge is buying real dips and letting them recover,
not chasing 1-minute momentum (which the fill lag kills: an order decided on a
bar fills at the NEXT bar's open, after the step already happened).

Strategy per asset:
- Reference: EMA(120) of 1-minute closes.
- Scale in, $125 a tranche (max $250 = 25% of starting equity per asset):
  tranche 1 when the close is >= 0.60% below EMA120, tranche 2 when it is
  >= 1.00% below EMA120.
- Scale out against the volume-weighted average FILL price (from the fills
  the harness reports, never from a guess): sell half at +0.90%, sell the
  rest at +1.50%.
- Stop-loss: sell everything at -1.50% vs the average fill price.
- Time exit: sell everything 480 bars (~8h) after the first tranche.
- 60-bar cooldown after a full exit before re-entering the same asset.
- Every trade costs ~31 bps round trip (10 bps fee + 5 bps slippage each
  way, plus tiny pool impact at this size), so targets sit well above cost.

Deterministic: no clock, no network, no randomness, no files outside the
repo. All decisions come from the bars the harness sends and the fills it
reports. Standard library only, via the kit's Python shim (vendor/).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- parameters (all in basis points unless noted) ---
EMA_LEN = 120
DIP1_BPS = 60        # tranche 1: close this far below EMA120
DIP2_BPS = 100       # tranche 2: close this far below EMA120
TP1_BPS = 90         # sell half this far above average fill price
TP2_BPS = 150        # sell the rest this far above average fill price
SL_BPS = 150         # sell everything this far below average fill price
HOLD_MAX_BARS = 480  # time exit, bars after the first tranche
COOLDOWN_BARS = 60   # bars to wait after a full exit before re-entering
TRANCHE_USDC = 125.0  # dollars per buy tranche
MAX_SLIPPAGE_BPS = 300  # fills move far less than this in one minute

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")


class AssetState:
    """Per-asset memory, driven only by bars and fills."""

    def __init__(self):
        self.closes = []          # closes in dollars, oldest first
        self.ema = None           # EMA(EMA_LEN) of closes
        self.avg_price = None     # volume-weighted average fill price, dollars
        self.bought_qty = 0       # raw units bought for the current position
        self.t2_done = False      # tranche 2 already filled
        self.t1_pending = False   # tranche 1 ordered, fill not yet seen
        self.t2_pending = False   # tranche 2 ordered, fill not yet seen
        self.t0 = -1              # bar of the first tranche's fill
        self.cool_until = -1      # bar before which no new entry

    def on_close(self, close):
        self.closes.append(close)
        if self.ema is None:
            self.ema = close
        else:
            k = 2.0 / (EMA_LEN + 1)
            self.ema += k * (close - self.ema)

    def reset_position(self):
        self.avg_price = None
        self.bought_qty = 0
        self.t2_done = False
        self.t1_pending = False
        self.t2_pending = False
        self.t0 = -1


# client_id -> (kind, symbol) for orders awaiting their fill report
_pending = {}
_assets = {s: AssetState() for s in SYMBOLS}


def _price_dollars(state, symbol):
    """Latest close in dollars, or None."""
    close = state.close(symbol)
    if close is None:
        return None
    scale = state.symbols[symbol]["price_scale"]
    return close / (10 ** scale)


def _process_fills(state, batch):
    """Fold the previous batch's fills into per-asset state.

    Buys set the average fill price (weighted by filled quantity); a fill
    that empties a position resets it and starts the cooldown. A rejected
    buy clears its pending flag and cools the asset down so a persistent
    rejection can never spam the same order bar after bar.
    """
    for fill in batch.get("fills", []):
        symbol = fill.get("symbol")
        if symbol not in _assets:
            continue
        asset = _assets[symbol]
        cid = fill.get("client_id")
        kind = _pending.pop(cid, (None, None))[0] if cid in _pending else None
        status = fill.get("status")
        if status == "rejected":
            if kind == "buy1":
                asset.t1_pending = False
            elif kind == "buy2":
                asset.t2_pending = False
            asset.cool_until = max(asset.cool_until, state.seq + 30)
            continue
        if status != "filled":
            continue
        try:
            qty = int(fill.get("qty", "0"))
            price = int(fill.get("price", "0"))
        except (TypeError, ValueError):
            continue
        if qty <= 0 or price <= 0:
            continue
        scale = state.symbols[symbol]["price_scale"]
        price_dollars = price / (10 ** scale)
        if fill.get("side") == "buy":
            if asset.avg_price is None:
                asset.avg_price = price_dollars
                asset.bought_qty = qty
            else:
                total = asset.bought_qty + qty
                asset.avg_price = (
                    asset.avg_price * asset.bought_qty + price_dollars * qty
                ) / total
                asset.bought_qty = total
            if kind == "buy1":
                asset.t1_pending = False
                if asset.t0 < 0:
                    asset.t0 = state.seq
            elif kind == "buy2":
                asset.t2_pending = False
                asset.t2_done = True
    # A position that is gone (sold, or flattened) resets its asset state.
    for symbol, asset in _assets.items():
        if symbol not in state.positions and asset.avg_price is not None:
            asset.reset_position()


def _buy_order(state, symbol, notional_units):
    """A buy order dict, or None when the size is not placeable."""
    room = state.weight_room(symbol)
    size = min(notional_units, state.cash, room)
    if size < 1_000_000:  # buys must spend at least 1 USDC
        return None
    cid = state.client_id()
    return (
        {"side": "buy", "symbol": symbol, "client_id": cid,
         "notional_quote_units": int(size),
         "max_slippage_bps": MAX_SLIPPAGE_BPS},
        cid,
    )


def on_batch(state, batch):
    if state.warming_up:
        return []
    _process_fills(state, batch)
    orders = []
    tranche_units = int(TRANCHE_USDC * 1_000_000)  # USDC has 6 decimals
    for symbol in SYMBOLS:
        asset = _assets[symbol]
        close = _price_dollars(state, symbol)
        if close is None:
            continue
        asset.on_close(close)
        if len(asset.closes) < EMA_LEN + 1 or asset.ema is None:
            continue
        holding = state.positions.get(symbol)
        qty = holding.qty if holding is not None else 0

        if qty <= 0:
            # Flat: tranche 1 only, after the cooldown, on a real dip.
            if asset.t1_pending or asset.avg_price is not None:
                continue
            if state.seq < asset.cool_until:
                continue
            if close <= asset.ema * (1 - DIP1_BPS / 10000.0):
                made = _buy_order(state, symbol, tranche_units)
                if made is not None:
                    order, cid = made
                    orders.append(order)
                    _pending[cid] = ("buy1", symbol)
                    asset.t1_pending = True
            continue

        # Holding a position: exits first, then the scale-in.
        avg = asset.avg_price
        if avg is None:
            continue
        half_sold = asset.bought_qty > 0 and qty <= 0.6 * asset.bought_qty
        if close >= avg * (1 + TP2_BPS / 10000.0) and half_sold:
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": qty, "max_slippage_bps": MAX_SLIPPAGE_BPS})
            asset.cool_until = state.seq + COOLDOWN_BARS
            continue
        if close <= avg * (1 - SL_BPS / 10000.0) or (
            asset.t0 >= 0 and state.seq - asset.t0 >= HOLD_MAX_BARS
        ):
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": qty, "max_slippage_bps": MAX_SLIPPAGE_BPS})
            asset.cool_until = state.seq + COOLDOWN_BARS
            continue
        if not half_sold and close >= avg * (1 + TP1_BPS / 10000.0):
            half = qty // 2
            if half > 0:
                orders.append({"side": "sell", "symbol": symbol,
                               "qty": half,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
            continue
        if not asset.t2_done and not asset.t2_pending:
            if close <= asset.ema * (1 - DIP2_BPS / 10000.0):
                made = _buy_order(state, symbol, tranche_units)
                if made is not None:
                    order, cid = made
                    orders.append(order)
                    _pending[cid] = ("buy2", symbol)
                    asset.t2_pending = True
    return orders


makefun_bars.run(on_batch)
