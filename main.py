import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

# Whale AI 1.0 — read-only Hyperliquid wallet watcher.
# It never signs transactions and never places/cancels orders.

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("DB_PATH", str(BASE_DIR / "whale_ai.db")))
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "1045035429").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else 0
WS_URL = "wss://api.hyperliquid.xyz/ws"
INFO_URL = "https://api.hyperliquid.xyz/info"
POSITION_POLL_SECONDS = max(30, int(os.getenv("POSITION_POLL_SECONDS", "60")))
MIN_ALERT_USD = max(0.0, float(os.getenv("MIN_ALERT_USD", "0")))
MAX_WALLETS = max(1, int(os.getenv("MAX_WALLETS", "20")))
ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("whale_ai")


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS wallets (
            address TEXT PRIMARY KEY,
            label TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            added_at INTEGER NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS positions (
            address TEXT NOT NULL,
            coin TEXT NOT NULL,
            szi REAL NOT NULL,
            entry_px REAL,
            position_value REAL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY(address, coin)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS seen_events (
            event_key TEXT PRIMARY KEY,
            seen_at INTEGER NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS position_baselines (
            address TEXT PRIMARY KEY,
            initialized_at INTEGER NOT NULL
        )""")


def get_wallets(enabled_only: bool = True) -> list[dict[str, Any]]:
    with db() as conn:
        sql = "SELECT address,label,enabled FROM wallets"
        if enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY added_at"
        return [dict(r) for r in conn.execute(sql).fetchall()]


def add_wallet(address: str, label: str) -> bool:
    with db() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO wallets(address,label,enabled,added_at) VALUES(?,?,1,?)",
            (address.lower(), label[:40], int(time.time())),
        )
        return cur.rowcount > 0


def remove_wallet(address: str) -> bool:
    with db() as conn:
        cur = conn.execute("DELETE FROM wallets WHERE address=?", (address.lower(),))
        conn.execute("DELETE FROM positions WHERE address=?", (address.lower(),))
        conn.execute("DELETE FROM position_baselines WHERE address=?", (address.lower(),))
        return cur.rowcount > 0


def toggle_wallet(address: str, enabled: bool) -> bool:
    with db() as conn:
        cur = conn.execute(
            "UPDATE wallets SET enabled=? WHERE address=?", (1 if enabled else 0, address.lower())
        )
        return cur.rowcount > 0


def is_new_event(key: str) -> bool:
    with db() as conn:
        try:
            conn.execute("INSERT INTO seen_events(event_key,seen_at) VALUES(?,?)", (key, int(time.time())))
            conn.execute("DELETE FROM seen_events WHERE seen_at < ?", (int(time.time()) - 7 * 86400,))
            return True
        except sqlite3.IntegrityError:
            return False


def get_position_map(address: str) -> dict[str, dict[str, Any]]:
    with db() as conn:
        rows = conn.execute("SELECT coin,szi,entry_px,position_value FROM positions WHERE address=?", (address,)).fetchall()
        return {r["coin"]: dict(r) for r in rows}


def has_position_baseline(address: str) -> bool:
    with db() as conn:
        return conn.execute("SELECT 1 FROM position_baselines WHERE address=?", (address,)).fetchone() is not None


def save_positions(address: str, positions: dict[str, dict[str, Any]]) -> None:
    now = int(time.time())
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO position_baselines(address,initialized_at) VALUES(?,?)", (address, now))
        conn.execute("DELETE FROM positions WHERE address=?", (address,))
        for coin, p in positions.items():
            conn.execute(
                "INSERT INTO positions(address,coin,szi,entry_px,position_value,updated_at) VALUES(?,?,?,?,?,?)",
                (address, coin, p["szi"], p.get("entry_px"), p.get("position_value"), now),
            )


def fmt_usd(value: float | None) -> str:
    if value is None:
        return "н/д"
    return f"${value:,.2f}"


def short_addr(address: str) -> str:
    return f"{address[:8]}…{address[-6:]}"


def coin_kind(coin: str) -> str:
    # Hyperliquid spot assets are commonly represented as @index or BASE/QUOTE.
    return "SPOT" if coin.startswith("@") or "/" in coin else "PERP"


class WhaleWatcher:
    def __init__(self, bot: Bot):
        self.bot = bot
        self.http: aiohttp.ClientSession | None = None
        self.last_wallet_signature: tuple[str, ...] = ()
        self.position_task: asyncio.Task | None = None

    async def notify(self, text: str) -> None:
        if not ADMIN_ID:
            return
        try:
            await self.bot.send_message(ADMIN_ID, text, parse_mode="HTML", disable_web_page_preview=True)
        except Exception:
            log.exception("Telegram notification failed")

    async def info(self, payload: dict[str, Any]) -> Any:
        assert self.http is not None
        async with self.http.post(INFO_URL, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def refresh_positions(self, wallet: dict[str, Any], initial: bool = False) -> None:
        address = wallet["address"]
        label = html.escape(wallet.get("label") or short_addr(address))
        try:
            state = await self.info({"type": "clearinghouseState", "user": address})
            current: dict[str, dict[str, Any]] = {}
            for item in state.get("assetPositions", []):
                p = item.get("position", {})
                coin = str(p.get("coin", "?"))
                szi = float(p.get("szi") or 0)
                if abs(szi) > 0:
                    current[coin] = {
                        "szi": szi,
                        "entry_px": float(p["entryPx"]) if p.get("entryPx") else None,
                        "position_value": abs(float(p.get("positionValue") or 0)),
                    }
            previous = get_position_map(address)
            if not initial and has_position_baseline(address):
                for coin in sorted(set(previous) | set(current)):
                    old = previous.get(coin, {"szi": 0.0})
                    new = current.get(coin, {"szi": 0.0})
                    old_szi, new_szi = float(old["szi"]), float(new["szi"])
                    if abs(old_szi) < 1e-12 and abs(new_szi) >= 1e-12:
                        action = "ОТКРЫТА"
                    elif abs(old_szi) >= 1e-12 and abs(new_szi) < 1e-12:
                        action = "ПОЛНОСТЬЮ ЗАКРЫТА"
                    elif old_szi * new_szi < 0:
                        action = "ПЕРЕВОРОТ LONG ↔ SHORT"
                    elif abs(new_szi) > abs(old_szi):
                        action = "УВЕЛИЧЕНА"
                    elif abs(new_szi) < abs(old_szi):
                        action = "УМЕНЬШЕНА / ЧАСТИЧНО ЗАКРЫТА"
                    else:
                        continue
                    value = float(new.get("position_value") or old.get("position_value") or 0)
                    if value < MIN_ALERT_USD and abs(old_szi) < 1e-12:
                        continue
                    direction = "LONG" if new_szi > 0 else "SHORT" if new_szi < 0 else "ЗАКРЫТА"
                    await self.notify(
                        f"🐳 <b>WHALE AI · {action}</b>\n"
                        f"Монета: <b>{html.escape(coin)}</b>\n"
                        f"Направление: <b>{direction}</b>\n"
                        f"Размер позиции: <b>{fmt_usd(value)}</b>\n"
                        f"Было: <code>{old_szi:g}</code> → стало: <code>{new_szi:g}</code>\n"
                        f"Кошелёк: <code>{html.escape(short_addr(address))}</code> ({label})"
                    )
            save_positions(address, current)
        except Exception:
            log.exception("Could not refresh positions for %s", address)

    async def position_loop(self) -> None:
        while True:
            wallets = get_wallets()
            for wallet in wallets:
                await self.refresh_positions(wallet, initial=False)
                await asyncio.sleep(0.12)
            await asyncio.sleep(POSITION_POLL_SECONDS)

    async def handle_fill(self, address: str, fill: dict[str, Any]) -> None:
        tid = fill.get("tid") or fill.get("hash") or ""
        key = f"fill:{address}:{tid}:{fill.get('time')}:{fill.get('coin')}:{fill.get('px')}:{fill.get('sz')}:{fill.get('side')}"
        if not is_new_event(key):
            return
        coin = str(fill.get("coin", "?"))
        direction = str(fill.get("dir") or fill.get("side") or "Сделка")
        kind = coin_kind(coin)
        if direction.lower() in {"b", "buy"}:
            direction = "ПОКУПКА"
        elif direction.lower() in {"a", "sell"}:
            direction = "ПРОДАЖА"
        px = float(fill.get("px") or 0)
        sz = float(fill.get("sz") or 0)
        notional = abs(px * sz)
        if notional < MIN_ALERT_USD:
            return
        label = next((w["label"] for w in get_wallets(False) if w["address"] == address), "")
        await self.notify(
            f"🐳 <b>WHALE AI · ИСПОЛНЕНИЕ СДЕЛКИ ({kind})</b>\n"
            f"Монета: <b>{html.escape(coin)}</b>\n"
            f"Действие: <b>{html.escape(direction)}</b>\n"
            f"Цена: <b>{fmt_usd(px)}</b>\n"
            f"Объём: <b>{sz:g}</b> · Сумма: <b>{fmt_usd(notional)}</b>\n"
            f"Кошелёк: <code>{html.escape(short_addr(address))}</code> {html.escape(label)}"
        )

    async def handle_order(self, address: str, item: dict[str, Any]) -> None:
        order = item.get("order", item)
        oid = order.get("oid") or item.get("oid")
        status = str(item.get("status") or item.get("statusType") or "обновление")
        key = f"order:{address}:{oid}:{status}:{item.get('statusTimestamp')}:{order.get('sz')}:{order.get('limitPx')}"
        if not is_new_event(key):
            return
        coin = str(order.get("coin", "?"))
        side = str(order.get("side", "?"))
        side_text = "BUY / ПОКУПКА" if side.upper() == "B" else "SELL / ПРОДАЖА" if side.upper() == "A" else "ОРДЕР"
        status_map = {
            "open": "ВЫСТАВЛЕН",
            "filled": "ИСПОЛНЕН",
            "canceled": "ОТМЕНЁН",
            "triggered": "СРАБОТАЛ",
            "rejected": "ОТКЛОНЁН",
            "marginCanceled": "ОТМЕНЁН ПО МАРЖЕ",
        }
        status_text = status_map.get(status, status)
        px = float(order.get("limitPx") or 0)
        size = float(order.get("sz") or order.get("origSz") or 0)
        notional = abs(px * size)
        if notional < MIN_ALERT_USD and status.lower() == "open":
            return
        order_type = "не определён по событию"
        if status.lower() == "open" and oid is not None:
            try:
                current_orders = await self.info({"type": "frontendOpenOrders", "user": address})
                matched = next((o for o in current_orders if str(o.get("oid")) == str(oid)), None)
                if matched:
                    order_type = str(matched.get("orderType") or order_type)
            except Exception:
                log.debug("Could not enrich order type for %s/%s", address, oid)
        label = next((w["label"] for w in get_wallets(False) if w["address"] == address), "")
        await self.notify(
            f"🐳 <b>WHALE AI · {html.escape(status_text)}</b>\n"
            f"Тип: <b>{side_text} ({coin_kind(coin)})</b>\n"
            f"Вид ордера: <b>{html.escape(order_type)}</b>\n"
            f"Монета: <b>{html.escape(coin)}</b>\n"
            f"Цена ордера: <b>{fmt_usd(px)}</b>\n"
            f"Остаток: <b>{size:g}</b> · Номинал: <b>{fmt_usd(notional)}</b>\n"
            f"ID ордера: <code>{html.escape(str(oid or 'н/д'))}</code>\n"
            f"Кошелёк: <code>{html.escape(short_addr(address))}</code> {html.escape(label)}\n"
            f"<i>Статус open означает, что ордер размещён и ожидает исполнения; исполнение подтверждается отдельным событием fill.</i>"
        )

    async def wallet_websocket_loop(self, address: str) -> None:
        import websockets
        while any(w["address"] == address for w in get_wallets()):
            try:
                async with websockets.connect(WS_URL, ping_interval=20, ping_timeout=20, close_timeout=5, max_size=2**22) as ws:
                    for channel in ("userFills", "orderUpdates", "userEvents"):
                        await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": channel, "user": address}}))
                    log.info("Subscribed wallet %s", address)
                    while any(w["address"] == address for w in get_wallets()):
                        raw = await asyncio.wait_for(ws.recv(), timeout=45)
                        message = json.loads(raw)
                        channel = message.get("channel")
                        data = message.get("data", {})
                        if channel == "subscriptionResponse":
                            continue
                        if channel == "userFills" and isinstance(data, dict):
                            if data.get("isSnapshot"):
                                continue
                            for fill in data.get("fills", []):
                                await self.handle_fill(address, fill)
                        elif channel == "orderUpdates":
                            orders = data if isinstance(data, list) else data.get("orders", []) if isinstance(data, dict) else []
                            for order in orders:
                                await self.handle_order(address, order)
                        elif channel == "user" and isinstance(data, dict):
                            if data.get("liquidation"):
                                liq = data["liquidation"]
                                await self.notify(
                                    f"🚨 <b>WHALE AI · ЛИКВИДАЦИЯ</b>\n"
                                    f"Кошелёк: <code>{html.escape(short_addr(address))}</code>\n"
                                    f"Данные: <code>{html.escape(json.dumps(liq, ensure_ascii=False)[:1200])}</code>"
                                )
                            # Fill notifications are handled by userFills to avoid duplicates.
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("WebSocket error for %s: %s", address, exc)
                await asyncio.sleep(5)

    async def websocket_manager(self) -> None:
        tasks: dict[str, asyncio.Task] = {}
        try:
            while True:
                active = {w["address"] for w in get_wallets()}
                for address in list(tasks):
                    if address not in active:
                        tasks[address].cancel()
                        await asyncio.gather(tasks.pop(address), return_exceptions=True)
                for address in active:
                    if address not in tasks:
                        tasks[address] = asyncio.create_task(self.wallet_websocket_loop(address))
                await asyncio.sleep(5)
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

    async def run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as self.http:
            # Establish a baseline before monitoring so old positions do not trigger alerts.
            for wallet in get_wallets():
                await self.refresh_positions(wallet, initial=True)
                await asyncio.sleep(0.15)
            self.position_task = asyncio.create_task(self.position_loop())
            websocket_task = asyncio.create_task(self.websocket_manager())
            try:
                await websocket_task
            finally:
                websocket_task.cancel()
                await asyncio.gather(websocket_task, return_exceptions=True)
                self.position_task.cancel()
                await asyncio.gather(self.position_task, return_exceptions=True)


def authorized(message: Message) -> bool:
    return bool(ADMIN_ID and message.from_user and message.from_user.id == ADMIN_ID)


def command_help() -> str:
    return (
        "🐳 <b>WHALE AI 1.0</b>\n\n"
        "<code>/add_wallet 0x... имя</code> — добавить кошелёк\n"
        "<code>/remove_wallet 0x...</code> — удалить кошелёк\n"
        "<code>/wallets</code> — список кошельков\n"
        "<code>/pause 0x...</code> — приостановить наблюдение\n"
        "<code>/resume 0x...</code> — возобновить наблюдение\n"
        "<code>/threshold 100000</code> — минимальный номинал сигнала в USD\n"
        "<code>/status</code> — состояние бота\n"
        "<code>/help</code> — помощь\n\n"
        "Режим только для чтения: бот не торгует и не запрашивает приватные ключи."
    )


def build_app() -> tuple[Bot, Dispatcher]:
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def start(message: Message):
        if not authorized(message):
            return
        await message.answer("Бот запущен. Добавь адреса кошельков командой /add_wallet.\n\n" + command_help(), parse_mode="HTML")

    @dp.message(Command("help"))
    async def help_cmd(message: Message):
        if authorized(message):
            await message.answer(command_help(), parse_mode="HTML")

    @dp.message(Command("add_wallet"))
    async def add_cmd(message: Message):
        if not authorized(message):
            return
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) < 2 or not ADDRESS_RE.fullmatch(parts[1]):
            await message.answer("Формат: <code>/add_wallet 0x... название</code>", parse_mode="HTML")
            return
        if len(get_wallets(False)) >= MAX_WALLETS and not any(w["address"] == parts[1].lower() for w in get_wallets(False)):
            await message.answer(f"Достигнут лимит {MAX_WALLETS} кошельков. Увеличь MAX_WALLETS в настройках.")
            return
        added = add_wallet(parts[1], parts[2] if len(parts) > 2 else "")
        await message.answer("Кошелёк добавлен. Подписка на его события начнётся автоматически." if added else "Этот кошелёк уже есть в списке.")

    @dp.message(Command("remove_wallet"))
    async def remove_cmd(message: Message):
        if not authorized(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2 or not ADDRESS_RE.fullmatch(parts[1]):
            await message.answer("Формат: <code>/remove_wallet 0x...</code>", parse_mode="HTML")
            return
        await message.answer("Кошелёк удалён." if remove_wallet(parts[1]) else "Кошелёк не найден.")

    @dp.message(Command("wallets"))
    async def wallets_cmd(message: Message):
        if not authorized(message):
            return
        wallets = get_wallets(False)
        if not wallets:
            await message.answer("Список пуст. Добавь первый адрес: /add_wallet 0x... имя")
            return
        lines = ["<b>Наблюдаемые кошельки:</b>"]
        for w in wallets:
            status = "🟢" if w["enabled"] else "⏸"
            label = html.escape(w["label"] or "без названия")
            lines.append(f"{status} <code>{w['address']}</code> — {label}")
        await message.answer("\n".join(lines), parse_mode="HTML")

    @dp.message(Command("pause"))
    async def pause_cmd(message: Message):
        if not authorized(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2 or not ADDRESS_RE.fullmatch(parts[1]):
            await message.answer("Формат: /pause 0x...")
            return
        await message.answer("Наблюдение приостановлено." if toggle_wallet(parts[1], False) else "Кошелёк не найден.")

    @dp.message(Command("resume"))
    async def resume_cmd(message: Message):
        if not authorized(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2 or not ADDRESS_RE.fullmatch(parts[1]):
            await message.answer("Формат: /resume 0x...")
            return
        await message.answer("Наблюдение возобновлено." if toggle_wallet(parts[1], True) else "Кошелёк не найден.")

    @dp.message(Command("threshold"))
    async def threshold_cmd(message: Message):
        global MIN_ALERT_USD
        if not authorized(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer(f"Текущий порог: ${MIN_ALERT_USD:,.0f}. Пример: /threshold 50000")
            return
        try:
            value = float(parts[1].replace(",", ""))
            if value < 0:
                raise ValueError
            MIN_ALERT_USD = value
            await message.answer(f"Минимальный порог уведомлений установлен: ${MIN_ALERT_USD:,.0f}")
        except ValueError:
            await message.answer("Укажи число, например /threshold 100000")

    @dp.message(Command("status"))
    async def status_cmd(message: Message):
        if not authorized(message):
            return
        wallets = get_wallets()
        await message.answer(
            "<b>WHALE AI · STATUS</b>\n"
            f"Мониторинг: {'активен' if watcher_task and not watcher_task.done() else 'не запущен'}\n"
            f"Кошельков в наблюдении: {len(wallets)}\n"
            f"Порог уведомлений: ${MIN_ALERT_USD:,.0f}\n"
            f"Проверка позиций: каждые {POSITION_POLL_SECONDS} сек.\n"
            "Биржа: Hyperliquid · режим: read-only",
            parse_mode="HTML",
        )

    return bot, dp


watcher_task: asyncio.Task | None = None


async def main() -> None:
    global watcher_task
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения.")
    if not ADMIN_ID:
        raise RuntimeError("Не задан ADMIN_ID (твой Telegram user ID) в переменных окружения.")
    init_db()
    bot, dp = build_app()
    watcher = WhaleWatcher(bot)
    watcher_task = asyncio.create_task(watcher.run())
    try:
        await dp.start_polling(bot)
    finally:
        watcher_task.cancel()
        await asyncio.gather(watcher_task, return_exceptions=True)
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
