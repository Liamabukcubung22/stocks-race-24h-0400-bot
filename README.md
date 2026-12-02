# stocks-race-24h-0400-bot

Dip-scale trading bot for the make.fun competition
**"Race a tokenized stock trading bot live for 24 hours"**
(`stocks-race-24h-20261202-0400`).

Trades NVDAx, QQQx, SPYx and TSLAx minute by minute on $1,000 of paper
money. Python 3.13, standard library only; the protocol shim in `vendor/`
is the kit's `sdk/makefun_bars.py` copied byte for byte.

## Strategy

The dev window is choppy with a slow upward drift: every house bot that
trades often loses money on it (momentum -$36, ema-cross -$65,
rsi-bollinger -$32, adx-momentum -$55), while buy-and-hold makes +$1.96
with only 4 trades. So the edge is buying real dips and letting them
recover, not chasing 1-minute momentum (the fill lag kills it: an order
decided on a bar fills at the NEXT bar's open, after the step happened).

Per asset, against EMA(120) of 1-minute closes:

- **Scale in**, $125 a tranche (max $250 = 25% of starting equity):
  tranche 1 at >= 0.60% below EMA120, tranche 2 at >= 1.00% below.
- **Scale out** against the volume-weighted average FILL price: sell half
  at +0.90%, the rest at +1.50%.
- **Stop-loss**: sell everything at -1.50% vs the average fill price.
- **Time exit**: sell everything 480 bars (~8h) after the first tranche.
- **Cooldown**: 60 bars after a full exit before re-entering the asset.

Every round trip costs ~31 bps (10 bps fee + 5 bps slippage each way,
plus tiny pool impact at this size), so the targets sit well above cost.

## Files

- `main.py` — the bot (entrypoint).
- `vendor/makefun_bars.py` — kit SDK shim, byte-for-byte copy.
- `.makefun/` — beacon anchor (`freshness.json`) and payout wallet
  (`owner.json`).

## Local grade

```
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```
