# Autumn — Discord Protection & Moderation Bot

Autumn is a multi-server Discord bot with anti-nuke detection, moderation,
logging, tickets, welcome/goodbye messages, and per-server settings.

## Requirements

- Python 3.10 or newer
- A Discord application and bot token
- The required Discord Gateway Intents enabled in the Developer Portal:
  - Server Members Intent
  - Message Content Intent

The bot also needs the relevant server permissions for the features you enable.
Do not grant Administrator automatically; grant only the permissions required
by the bot and keep its role above roles it needs to moderate.

## Run locally or on Ubuntu

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
python bot.py
```

Put your real token in `.env` as `BOT_TOKEN=...`.
Never commit or upload `.env`.

## Database

On first startup, Autumn creates `bot_settings.sqlite3` beside `bot.py`.
This database stores server configuration, warnings, tickets, and blocked terms.
It is intentionally excluded from Git. Back it up privately on your server;
do not publish it because it may contain server-specific data.

## Configuration

- `BOT_TOKEN` — required Discord bot token.
- `MINECRAFT_SERVER_IP` — optional value used by `!ip`.

## Commands

Run `!help` in a server for the bot's command list.

## Security

- Keep `.env`, tokens, private keys, and database files out of GitHub.
- If a token is ever exposed, reset it in the Discord Developer Portal.
- Review the bot's permissions before inviting it to a server.
- This project is provided as-is; test changes in a private test server first.
