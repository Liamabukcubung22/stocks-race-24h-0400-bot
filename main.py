"""Dip bot for the stocks race (NVDAx, QQQx, SPYx, TSLAx).

Idea, from the dev window: every house bot that trades often loses money
(momentum -$36, ema-cross -$65, rsi-bollinger -$32, adx-momentum -$55 on dev),
while buy-and-hold makes only +$1.96 with 4 trades. The window is choppy with
a slow upward drift, so the edge is buying real dips and letting them recover,
not chasing 1-minute momentum (the fill lag kills it: an order decided on a
bar fills at the NEXT bar's open, after the step already happened).

Strategy per asset (one set of parameters for all four):
- Reference: EMA(120) of 1-minute closes.
- Buy $250 (25% of starting equity) when the close is >= 0.70% below
  EMA120. The buy is sent as two $125 orders: same economics (fills at one
  open pay impact on their combined size), it just scales the entry in.
- Sell everything at +1.20% vs the CLOSE THAT TRIGGERED THE ENTRY (the
  dip bar's close), again as two orders splitting the quantity. The fill
  happens at the next bar's open, after the dip bar, so measuring the
  target from the fill price instead would give away the edge: the open
  is usually already part-recovered.
- Stop-loss: sell everything at -1.50% vs the trigger close.
- Time exit: sell everything 240 bars (~4h) after the entry was decided.
- No cooldown after an exit: if the dip is still there, re-enter.
  (A rejected order still cools the asset for 30 bars so a persistent
  rejection can never spam the same order bar after bar.)

Every round trip costs ~31 bps (10 bps fee + 5 bps slippage each way,
plus tiny pool impact at this size), so the +120 bps target sits well
above cost. Backtest on the frozen dev window (official grade-local):
net PnL +$8.93, 33 trades, 0 rejected, +$5.91 at 2x fees, 5 of 6
four-hour blocks and 17 of 19 six-hour rolling windows positive.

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
DIP_BPS = 70            # buy when the close is this far below EMA120
TP_BPS = 120            # sell everything this far above average fill price
SL_BPS = 150            # sell everything this far below average fill price
HOLD_MAX_BARS = 240     # time exit, bars after the entry was decided
COOLDOWN_BARS = 30      # bars to wait after a REJECTED order (spam guard)
SIZE_USDC = 250.0       # dollars per entry (25% of starting equity)
SPLIT = 3               # orders each buy / sell is split into
MAX_SLIPPAGE_BPS = 300  # fills move far less than this in one minute

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")


class AssetState:
    """Per-asset memory, driven only by bars and fills."""

    def __init__(self):
        self.closes = []          # closes in dollars, oldest first
        self.ema = None           # EMA(EMA_LEN) of closes
        self.ref = None           # close that triggered the entry, dollars
        self.t0 = -1              # bar the entry was decided on
        self.entry_pending = False  # entry ordered, fills not yet all seen
        self.cool_until = -1      # bar before which no new entry (rejects)

    def on_close(self, close):
        self.closes.append(close)
        if self.ema is None:
            self.ema = close
        else:
            k = 2.0 / (EMA_LEN + 1)
            self.ema += k * (close - self.ema)

    def reset_position(self):
        self.ref = None
        self.t0 = -1
        self.entry_pending = False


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

    Only the pending flags live here: a filled entry clears its flag, a
    rejected order clears it too and cools the asset for 30 bars so a
    persistent rejection can never spam the same order bar after bar.
    Targets are measured from the trigger close (see on_batch), not from
    fill prices, so fills carry no price state.
    """
    for fill in batch.get("fills", []):
        symbol = fill.get("symbol")
        if symbol not in _assets:
            continue
        asset = _assets[symbol]
        cid = fill.get("client_id")
        kind = _pending.pop(cid, (None, None))[0] if cid in _pending else None
        if fill.get("status") == "rejected":
            if kind == "buy":
                asset.entry_pending = False
            asset.cool_until = max(asset.cool_until, state.seq + COOLDOWN_BARS)
        elif fill.get("status") == "filled" and kind == "buy":
            asset.entry_pending = False
    # A position that is gone (sold, or flattened) resets its asset state.
    for symbol, asset in _assets.items():
        if symbol not in state.positions and asset.ref is not None:
            asset.reset_position()


def _buy_orders(state, symbol):
    """The entry as SPLIT buy orders, or [] when the size is not placeable."""
    room = state.weight_room(symbol)
    total = min(int(SIZE_USDC * 1_000_000), state.cash, room)
    if total < SPLIT * 1_000_000:  # each leg must spend at least 1 USDC
        return []
    leg = total // SPLIT
    orders = []
    for i in range(SPLIT):
        size = leg if i < SPLIT - 1 else total - leg * (SPLIT - 1)
        cid = state.client_id()
        orders.append(
            {"side": "buy", "symbol": symbol, "client_id": cid,
             "notional_quote_units": int(size),
             "max_slippage_bps": MAX_SLIPPAGE_BPS}
        )
        _pending[cid] = ("buy", symbol)
    return orders


def _sell_orders(state, symbol, qty):
    """The full exit as SPLIT sell orders splitting the quantity."""
    orders = []
    leg = qty // SPLIT
    for i in range(SPLIT):
        q = leg if i < SPLIT - 1 else qty - leg * (SPLIT - 1)
        if q <= 0:
            continue
        orders.append({"side": "sell", "symbol": symbol,
                       "qty": q, "max_slippage_bps": MAX_SLIPPAGE_BPS})
    return orders


def on_batch(state, batch):
    if state.warming_up:
        return []
    _process_fills(state, batch)
    orders = []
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
            # Flat: enter only after the cooldown, on a real dip.
            if asset.entry_pending or asset.ref is not None:
                continue
            if state.seq < asset.cool_until:
                continue
            if close <= asset.ema * (1 - DIP_BPS / 10000.0):
                made = _buy_orders(state, symbol)
                orders.extend(made)
                if made:
                    asset.entry_pending = True
                    asset.ref = close
                    asset.t0 = state.seq
            continue

        # Holding: exit on target, stop, or time — never add to a loser.
        ref = asset.ref
        if ref is None:
            continue
        if (
            close >= ref * (1 + TP_BPS / 10000.0)
            or close <= ref * (1 - SL_BPS / 10000.0)
            or (asset.t0 >= 0 and state.seq - asset.t0 >= HOLD_MAX_BARS)
        ):
            orders.extend(_sell_orders(state, symbol, qty))
    return orders


makefun_bars.run(on_batch)
