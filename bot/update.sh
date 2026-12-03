#!/bin/bash
# Get the newest bot code and restart:  bash /opt/bot/app/bot/update.sh
set -e
git config --global --add safe.directory /opt/bot/app 2>/dev/null || true
git -C /opt/bot/app pull -q
/opt/bot/venv/bin/pip install -q requests pandas numpy
sh /opt/bot/app/bot/perms.sh
cp /opt/bot/app/bot/futures-bot.service /etc/systemd/system/futures-bot.service
systemctl daemon-reload; systemctl restart futures-bot
echo "Updated to $(git -C /opt/bot/app log -1 --format='%h %s')"
