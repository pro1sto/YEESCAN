# Whale AI 1.0 — Hyperliquid Watcher

Read-only Telegram monitor for a manually managed list of Hyperliquid wallet addresses.
It does not place trades, cancel orders, sign transactions, or request private keys.

## Features in this first test build

- Manually add/remove/pause/resume watched wallets from Telegram.
- Subscribe to Hyperliquid `userFills`, `orderUpdates`, and `userEvents` WebSocket streams.
- Notify about observed fills, limit-order status changes, and liquidation events.
- Poll each wallet's perp clearinghouse state to detect position opens, increases, reductions, closes, and direction reversals.
- Store wallet list, position baselines, and event deduplication keys in SQLite.
- Restrict bot commands and alerts to one configured Telegram user ID.

## Important limitations

- This version monitors Hyperliquid only. It cannot see activity on another exchange or another wallet controlled by the same person unless that address is also added.
- A limit order being placed is not an executed trade. The bot reports order status separately from fills.
- Spot/perp classification is best-effort based on Hyperliquid coin identifiers and fill direction; validate against the first live events.
- Position changes are detected by periodic snapshots (default 60 seconds), not guaranteed tick-by-tick. Fill and order events use WebSocket streams.
- Public exchange APIs can change, and WebSocket disconnects/reconnects may cause gaps. Treat alerts as monitoring information, not trading instructions.
- `MIN_ALERT_USD` defaults to `0` for the first test so small events are not hidden. Set it higher (for example `100000`) to filter fills and new orders. Position state changes have a looser threshold rule. The bot enriches new open orders through `frontendOpenOrders` when possible to display the exchange-reported order type.
- Start with a few manually selected addresses. The default wallet cap is 20 to keep the first test lightweight.

## Local run

1. Create a Telegram bot with @BotFather.
2. Copy `.env.example` to `.env` and fill `BOT_TOKEN` and `ADMIN_ID`.
3. Install dependencies: `pip install -r requirements.txt`.
4. Export environment variables from `.env` (or configure them in your hosting panel).
5. Run: `python main.py`.
6. In Telegram, send `/start`, then `/add_wallet 0x... whale-name`.

## BotHost

Upload `main.py` and `requirements.txt` (and optionally `.env.example`). Set the environment variables in the BotHost settings; do not upload a real `.env` file to a public repository. Set the start command to `python main.py`.

Make sure the host provides persistent disk storage for `whale_ai.db`; otherwise the wallet list and history may be lost after a redeploy/restart.

## Telegram commands

- `/start`, `/help`
- `/add_wallet 0x... label`
- `/remove_wallet 0x...`
- `/wallets`
- `/pause 0x...`
- `/resume 0x...`
- `/threshold 100000` (use `0` for all sizes)
- `/status`

## First test checklist

1. Start with one known wallet you are comfortable monitoring.
2. Check `/status` and `/wallets`.
3. Compare a notification with the wallet's Hyperliquid activity page.
4. Verify separately: an order placed, an order canceled, a fill, and a position change.
5. Only after these checks, add more wallets or lower the threshold.
