#!/bin/bash
# Asks for the keys one by one (input is hidden) and saves them in /opt/bot/.env, then (re)starts the bot.
#   bash /opt/bot/app/bot/setkeys.sh
set -e
F=/opt/bot/.env
ask() {  # name, prompt   (the value goes to python via stdin, never onto a command line)
  read -r -s -p "$2: " v < /dev/tty; echo
  printf '%s' "$v" | NAME="$1" FILE="$F" python3 -c '
import os, sys
v = "".join(sys.stdin.read().split()); n, f = os.environ["NAME"], os.environ["FILE"]
if not v: print("  (empty, kept the old value)"); sys.exit()
lines = open(f).read().splitlines(); done = False
for i, l in enumerate(lines):
    if l.startswith(n + "="): lines[i] = n + "=" + v; done = True
if not done: lines.append(n + "=" + v)
open(f, "w").write("\n".join(lines) + "\n"); print(f"  saved ({len(v)} characters)")'
  unset v
}
ask KRAKEN_KEY "Kraken PUBLIC key (paste, then Enter)"
ask KRAKEN_SECRET "Kraken PRIVATE key"
ask TELEGRAM_TOKEN "Telegram bot token (from BotFather)"
ask TELEGRAM_CHAT_ID "Telegram chat id (same number as TELEGRAM_CHAT_ID in Render)"
chown root:bot "$F"; chmod 640 "$F"
systemctl restart futures-bot
echo "Bot (re)started. Check Telegram for the 'Bot started' message."
