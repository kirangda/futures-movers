#!/bin/bash
# Get the newest bot code and restart:  bash /opt/bot/app/bot/update.sh
set -e
sudo -u bot git -C /opt/bot/app pull -q
cp /opt/bot/app/bot/futures-bot.service /etc/systemd/system/futures-bot.service
systemctl daemon-reload; systemctl restart futures-bot
echo "Updated to $(sudo -u bot git -C /opt/bot/app log -1 --format='%h %s')"
