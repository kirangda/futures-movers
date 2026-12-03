---
title: Futures Movers
emoji: 📈
colorFrom: green
colorTo: red
sdk: docker
app_port: 7860
pinned: false
---

# Futures Movers

Kraken Pro perpetual futures scanner (EU): top movers by 24h change and volume, 1h/4h/1d trend,
candlestick and chart patterns, Fibonacci levels, a waiting limit-order ladder with a
+1% net take-profit, and a no-stop history check. Interactive charts, a Scan now button,
auto-scan every few minutes, and a live price for the selected coin.

## Run on your own computer
    pip install -r requirements.txt
    uvicorn server:app --port 8000
Open http://localhost:8000

## Settings (environment variables)
- `SCAN_EVERY_MIN` - minutes between automatic scans (default 1)
- `TZ_NAME` - time zone for the "snapshot" time (default Europe/Berlin)

Uses only KuCoin's public market data (no API keys).

## Phone notifications (work even when the app is closed)
The server sends a push when any coin turns to "Enter now" (warnings included).
- **ntfy (easiest):** install the ntfy app, subscribe to a long random topic name, and set `NTFY_TOPIC` to the same name in Render → Environment. If alerts fail with `ntfy 429` (Render's shared IP hit ntfy's free limit), create a free ntfy.sh account, make an access token, and add it as `NTFY_TOKEN`.
- **Telegram:** create a bot with @BotFather, then set `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID`.
On Render the app pings itself every 10 minutes (via `RENDER_EXTERNAL_URL`) so scans and alerts keep running while the app is closed.
Keep the topic name private: anyone who knows it can read the alerts.

## Signal tracker (keeps every "Enter now" and its result)
Every Enter now signal is logged as a paper trade (1,000 EUR at 2x, +1.2% target, time exit, liquidation)
and followed to its result. To keep the log across restarts, add `GITHUB_TOKEN` in Render → Environment:
a fine-grained token with access to this repository only and **Contents: Read and write**.
The log is saved to `signal-log.json` on a separate `signal-log` branch, which does not trigger deploys.
