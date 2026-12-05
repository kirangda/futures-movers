#!/bin/bash
# Get the newest bot code and restart:  sudo bash /opt/bot/app/bot/update.sh
set -e
git config --global --get-all safe.directory 2>/dev/null | grep -qx /opt/bot/app || git config --global --add safe.directory /opt/bot/app
# safety copy of the database before anything changes (consistent copy even while the bot runs)
[ -f /opt/bot/data/bot.db ] && /opt/bot/venv/bin/python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close()" /opt/bot/data/bot.db "/opt/bot/data/bot.db.backup-$(date +%F-%H%M)" && echo "Database backed up."
git -C /opt/bot/app pull -q
/opt/bot/venv/bin/pip install -q requests pandas numpy
sh /opt/bot/app/bot/perms.sh
cp /opt/bot/app/bot/futures-bot.service /etc/systemd/system/futures-bot.service
systemctl daemon-reload; systemctl restart futures-bot
echo "Updated to $(git -C /opt/bot/app log -1 --format='%h %s'). Checking that the bot stays up (40 s)..."
sleep 40
if systemctl is-active --quiet futures-bot && [ "$(systemctl show -p NRestarts --value futures-bot)" = "0" ]; then
  echo "OK: bot is running."
else
  echo "PROBLEM: the bot is not running or keeps restarting. Last log lines:"; journalctl -u futures-bot -n 25 --no-pager; exit 1
fi
