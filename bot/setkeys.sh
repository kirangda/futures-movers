#!/bin/bash
# Asks for the keys one by one (input is hidden) and saves them in /opt/bot/.env, then (re)starts the bot.
#   bash /opt/bot/app/bot/setkeys.sh
set -e
F=/opt/bot/.env
ask() {  # name, prompt
  read -r -s -p "$2: " v < /dev/tty; echo
  v="$(echo -n "$v" | tr -d '[:space:]')"
  if [ -z "$v" ]; then echo "  (empty, kept the old value)"; return; fi
  if grep -q "^$1=" "$F"; then sed -i "s|^$1=.*|$1=${v//|/\\|}|" "$F"; else echo "$1=$v" >> "$F"; fi
  echo "  saved ($(echo -n "$v" | wc -c) characters)"
}
ask KRAKEN_KEY "Kraken PUBLIC key (paste, then Enter)"
ask KRAKEN_SECRET "Kraken PRIVATE key"
ask TELEGRAM_TOKEN "Telegram bot token (from BotFather)"
ask TELEGRAM_CHAT_ID "Telegram chat id (same number as TELEGRAM_CHAT_ID in Render)"
chown bot:bot "$F"; chmod 600 "$F"
systemctl restart futures-bot
echo "Bot (re)started. Check Telegram for the 'Bot started' message."
