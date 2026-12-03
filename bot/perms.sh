#!/bin/sh
# Run as root before every bot start (ExecStartPre=+ in the service): the bot account can read the code but only
# write its own data folder. Also moves the database from the old location (/opt/bot/bot.db) once.
mkdir -p /opt/bot/data
if [ -f /opt/bot/bot.db ] && [ ! -f /opt/bot/data/bot.db ]; then mv /opt/bot/bot.db /opt/bot/data/bot.db; fi
chown root:root /opt/bot && chmod 755 /opt/bot
chown -R root:root /opt/bot/app /opt/bot/venv && chmod -R go-w /opt/bot/app /opt/bot/venv
chown -R bot:bot /opt/bot/data && chmod 700 /opt/bot/data
[ -f /opt/bot/.env ] && chown root:bot /opt/bot/.env && chmod 640 /opt/bot/.env
exit 0
