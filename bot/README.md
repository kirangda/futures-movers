# Trading bot (Kraken Pro perpetuals)

Uses the app's own signal engine (`../scanner3.py`) and the tested Combo rules:
1d Fib short, Trend + dip, Trend short, 4h Fib short v2 · 500 € margin x2 per trade · max 3 open ·
max 2 × 4h Fib short, max 1 × 1d Fib short · one trade per coin · entries 07–23 Berlin.

**Paper mode** (current): no orders are sent. Entries fill at the live bid/ask, exits are followed on
1-minute candles (target, stop, time limit) with Kraken fees and funding. Telegram: every entry, exit,
skipped signal, a daily report at 22:00, and commands /status /pause /resume /balance.

Server: `install.sh` (once), keys in `/opt/bot/.env`, `systemctl start futures-bot`,
logs `journalctl -u futures-bot -f`, update `bash /opt/bot/app/bot/update.sh`.
