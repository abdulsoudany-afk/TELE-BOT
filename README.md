# Telegram Channel Moderator

Deletes stickers and Telegram invite links from monitored channels.

## Required environment variables (set on Render, NOT in code)
- TELEGRAM_API_ID
- TELEGRAM_API_HASH
- TELEGRAM_STRING_SESSION

Generate a session locally:
    python main.py --generate-session
