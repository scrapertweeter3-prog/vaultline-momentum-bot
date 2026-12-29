# vaultline-momentum-bot

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/scrapertweeter3-prog/vaultline-momentum-bot/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/scrapertweeter3-prog/vaultline-momentum-bot/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

# predicted-crypto-week-02 entry (BTC-USD long/flat trend bot)

## Strategy

- Feed: Kraken public 1-hour OHLC for BTC-USD, using closed candles only.
- Indicator: 24-candle simple moving average (SMA24) of closes, and the 24-hour return.
- Entry: when the latest closed close is above SMA24 and the 24h return is positive, buy BTC-USD spot with at most 20% of account equity.
- Exit: when the latest closed close falls back below SMA24, sell the exact quantity held (full close).
- Otherwise hold. Spot only, no leverage, no perpetuals.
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
