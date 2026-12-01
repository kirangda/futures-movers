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

KuCoin USDT-M futures scanner: top movers by 24h change and volume, 1h/4h/1d trend,
candlestick and chart patterns, Fibonacci levels, a waiting limit-order ladder with a
+1% net take-profit, and a no-stop history check. Interactive charts, a Scan now button,
auto-scan every few minutes, and a live price for the selected coin.

## Run on your own computer
    pip install -r requirements.txt
    uvicorn server:app --port 8000
Open http://localhost:8000

## Settings (environment variables)
- `SCAN_EVERY_MIN` - minutes between automatic scans (default 5)
- `TZ_NAME` - time zone for the "snapshot" time (default Europe/Berlin)

Uses only KuCoin's public market data (no API keys).
