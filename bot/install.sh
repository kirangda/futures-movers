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
id bot > /dev/null 2>&1 || useradd -r -m -d /opt/bot -s /usr/sbin/nologin bot
if [ -d /opt/bot/app/.git ]; then sudo -u bot git -C /opt/bot/app pull -q; else git clone -q https://github.com/kirangda/futures-movers /opt/bot/app; fi
echo "== python"
[ -d /opt/bot/venv ] || python3 -m venv /opt/bot/venv
/opt/bot/venv/bin/pip install -q --upgrade pip > /dev/null
/opt/bot/venv/bin/pip install -q requests pandas numpy
if [ ! -f /opt/bot/.env ]; then
cat > /opt/bot/.env <<'ENV'
# Futures bot settings. Fill in the 4 lines below, save with Ctrl+O, Enter, exit with Ctrl+X.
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
chown -R bot:bot /opt/bot; chmod 600 /opt/bot/.env
cp /opt/bot/app/bot/futures-bot.service /etc/systemd/system/futures-bot.service
systemctl daemon-reload; systemctl enable -q futures-bot
echo
echo "Done. Next: nano /opt/bot/.env   (fill in the keys), then: systemctl start futures-bot"
