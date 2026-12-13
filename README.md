# yt-discord-bot

Python notifier that posts new YouTube uploads, premieres and live streams to a Discord channel through a webhook. Can also announce posts from a Substack RSS feed.

## Features

- Announces premieres and live streams when they start, not when they are scheduled
- Adaptive polling: every 15 minutes when idle, every 30 seconds near a premiere
- Quota-aware: reads the uploads playlist in pages instead of using search
- Stores posted IDs to avoid duplicates; failed posts retry next cycle
- Seeds silently on first run and skips items older than 48 hours
- Warns when a queued premiere is close to falling outside the lookback window
- `status.py` shows queued premieres and recently recorded items

## Setup

Requires Python 3.10 to 3.12, Poetry, a YouTube Data API v3 key and a Discord webhook.

```sh
poetry install --no-root
cp .env.example .env    # fill in values
set -a; source .env; set +a
poetry run python main.py
```

For unattended use, run it as a systemd user service with `.env` as the `EnvironmentFile`.
