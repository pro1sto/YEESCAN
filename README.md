# Whale AI 2.0

Telegram admin bot for monitoring manually added Hyperliquid wallet addresses.

## Notifications
- New LONG position
- New SHORT position
- Full position closure
- WHALE CONSENSUS: multiple tracked wallets open positions in the same coin/direction within a time window

Position increases and partial reductions are recorded silently and do not generate Telegram alerts.

## Requirements
- Python 3.10+
- Telegram bot token from BotFather
- Numeric Telegram admin ID
- BotHost or another always-on Python host

## Install
1. Upload the project files to your hosting.
2. Install dependencies:
   `pip install -r requirements.txt`
3. Copy `.env.example` to `.env`.
4. Set `BOT_TOKEN` and `ADMIN_ID`.
5. Start:
   `python main.py`

The SQLite database `whale_ai.db` is created automatically in the project directory.

## Telegram commands
- `/start` — admin menu
- `/add_wallet 0x... Label` — add a tracked address
- `/remove_wallet ID` — remove wallet (ID shown in wallet list)
- `/threshold 25000` — minimum USD notional for opening alerts
- `/consensus 2 15` — at least 2 distinct wallets within 15 minutes

## Important behavior
- Adding a wallet takes an initial snapshot and does not alert for positions that were already open.
- A position is treated as new when it appears in the current snapshot and was absent in the previous snapshot.
- A position is treated as fully closed when it disappears from the current snapshot.
- A direction reversal is reported as a close plus a new open.
- Partial reductions and increases are saved as `CHANGE` history events but are not notified.
- The monitor polls the Hyperliquid `clearinghouseState` info endpoint. This is snapshot-based monitoring, so alerts can be delayed by up to roughly the polling interval and brief open/close events between snapshots can be missed.
- The bot only reads public account data. It does not need wallet private keys and cannot place trades.

## First test
Add one address you know has active positions. Confirm that existing positions appear under Positions without triggering new-open alerts. Then wait for a genuinely new position or use a test wallet.

## Notes
This is an initial implementation. Before relying on it for trading decisions, test it with several wallets and compare its positions and event detection against Hyperliquid's UI/API. It is an alerting/analytics tool, not a trading signal guarantee.
