#!/bin/bash
# One-time setup on a fresh Ubuntu 24.04 server (run as root):
#   curl -fsSL https://raw.githubusercontent.com/kirangda/futures-movers/main/bot/install.sh | bash
set -e
echo "== packages"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git python3-venv ufw > /dev/null
echo "== firewall (only SSH in)"
ufw allow OpenSSH > /dev/null; ufw --force enable > /dev/null
echo "== user + code"
id bot > /dev/null 2>&1 || useradd -r -d /opt/bot -s /usr/sbin/nologin bot
mkdir -p /opt/bot
git config --global --add safe.directory /opt/bot/app 2>/dev/null || true
if [ -d /opt/bot/app/.git ]; then git -C /opt/bot/app pull -q; else git clone -q https://github.com/kirangda/futures-movers /opt/bot/app; fi
echo "== python"
[ -d /opt/bot/venv ] || python3 -m venv /opt/bot/venv
/opt/bot/venv/bin/pip install -q --upgrade pip > /dev/null
/opt/bot/venv/bin/pip install -q requests pandas numpy
if [ ! -f /opt/bot/.env ]; then
cat > /opt/bot/.env <<'ENV'
# Futures bot settings (set the keys with: bash /opt/bot/app/bot/setkeys.sh)
KRAKEN_KEY=
KRAKEN_SECRET=
TELEGRAM_TOKEN=
TELEGRAM_CHAT_ID=
# Do not change these during the paper test
MODE=paper
START_BALANCE=1500
MARGIN=500
LEVERAGE=2
ENV
fi
sh /opt/bot/app/bot/perms.sh
cp /opt/bot/app/bot/futures-bot.service /etc/systemd/system/futures-bot.service
systemctl daemon-reload; systemctl enable -q futures-bot
echo
echo "Done. Next: bash /opt/bot/app/bot/setkeys.sh"
