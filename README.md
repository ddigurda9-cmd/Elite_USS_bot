# ELITE_USS Telegram Account Catalog

Python Telegram bot + aiohttp Mini App server.

## Railway variables

Required:
- `BOT_TOKEN`: token from BotFather (keep it secret).
- `ADMIN_IDS`: comma-separated numeric Telegram user IDs.
- `WEBAPP_URL`: public HTTPS Railway domain.

Recommended:
- `DB_PATH=/data/elite_uss.db` with a Railway Volume mounted at `/data`.
- `ALLOW_DEMO_PAYMENTS=false` (default). Demo account listings are not real offers and cannot be purchased.
- `SUPPORT_USERNAME`: support account username without @.
- `LOG_LEVEL=INFO`.

## Admin commands

- `/admin` — show admin commands.
- `/orders_pending` — list pending/processing orders.
- `/deliver ID order_details` — send order details and mark the order completed only after Telegram accepts the message.
- `/refund ID` — request a Telegram Stars refund using the saved Telegram payment charge ID.
- `/tickets` — list open support tickets.
- `/take ID` — claim a support ticket.
- `/reply ID text` — reply to a buyer through the bot.
- `/close ID` — close a support ticket.
- `/myid` — show your Telegram numeric ID.

## Important payment notes

- New successful payments save `telegram_payment_charge_id`, which is required for a Stars refund.
- Orders created by older versions may not contain that ID. The bot will refuse to mark those orders refunded; do not claim a refund succeeded unless Telegram confirms it.
- Refunds of completed/delivered orders are blocked by the bot for manual review.
- Do not enable account sales or transfer workflows until the source, ownership, lawful transfer conditions, accurate descriptions, fulfilment, and support process have been reviewed. Do not facilitate spam, fraud, or ban evasion.
- Never commit `.env` or expose `BOT_TOKEN`.

## Database persistence

SQLite needs a persistent Railway Volume mounted at `/data`. The `/tmp` directory is temporary and can be cleared on restart/redeploy. The app creates the parent directory for `DB_PATH`, but it cannot make a temporary filesystem persistent.
