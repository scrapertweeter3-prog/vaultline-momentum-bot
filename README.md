# vaultline-momentum-bot

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/scrapertweeter3-prog/vaultline-momentum-bot/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/scrapertweeter3-prog/vaultline-momentum-bot/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

# predicted-crypto-week-02 entry (BTC/ETH/SOL-USD long/flat trend bot)

## Strategy

- Universe: three crypto spot symbols, no leverage, no perpetuals: BTC-USD (Kraken XBTUSD), ETH-USD (Kraken ETHUSD), SOL-USD (Kraken SOLUSD).
- Feed: Kraken public 1-hour OHLC per symbol, using closed candles only.
- Indicator: 24-candle simple moving average (SMA24) of closes, and the 24-hour return. Evaluated independently for each symbol every pass.
- Entry: when the symbol's latest closed close is above its SMA24 and its 24h return is positive and the symbol is flat, buy that symbol spot with 25% of account equity (per-order cap on the platform): qty = 0.25 * equity / last close, rounded down to 6 decimals; if the venue refuses the quantity for precision the order is retried with fewer decimals.
- Exit: when the symbol's latest closed close falls back below its SMA24, sell the exact quantity held for that symbol (full close).
- Otherwise hold. A position held in one symbol never blocks or triggers trades in another symbol.
- Every order is tagged `client_order_id = mf1.<RACE_COMMIT8>.<n>` with n persisted in state.json beside the script (incremented before send so ids are never reused).

## Run

Loop (polls every 60 seconds):

    CT_API_KEY=your_key RACE_COMMIT8=abcd1234 python3 live_bot.py

One pass:

    CT_API_KEY=your_key RACE_COMMIT8=abcd1234 python3 live_bot.py --once

Dry run (reads Kraken prices, prints the intended action, no trading API calls, no key needed):

    python3 live_bot.py --dry-run

Optional: set PREDICTED_API_URL to override the default https://api.predicted.gg.

## Files

- live_bot.py: the trading bot (Python 3 stdlib only).
- main.py: sandbox entrypoint, copies /bot/PREDICTED.json byte for byte to /output/PREDICTED.json.
- state.json: order counter, created on first real order.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
