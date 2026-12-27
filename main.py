import asyncio
import logging
import os
import re
import time
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramAPIError
from dotenv import load_dotenv

from database import Database
from hyperliquid_api import HyperliquidAPI

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "1045035429"))
POLL_SECONDS = max(10, int(os.getenv("POLL_SECONDS", "20")))
CONSENSUS_WINDOW_MINUTES = max(1, int(os.getenv("CONSENSUS_WINDOW_MINUTES", "15")))
CONSENSUS_MIN_WALLETS = max(2, int(os.getenv("CONSENSUS_MIN_WALLETS", "2")))
DEFAULT_MIN_POSITION_USD = float(os.getenv("MIN_POSITION_USD", "10000"))
DB_PATH = os.getenv("DB_PATH", "whale_ai.db")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("whale_ai")

if not BOT_TOKEN or ADMIN_ID == 0:
    raise RuntimeError("Заполните BOT_TOKEN и ADMIN_ID в .env")

db = Database(DB_PATH)
# HyperliquidAPI создаём только внутри работающего asyncio event loop.
# aiohttp.ClientSession нельзя создавать на уровне импорта модуля.
api = None
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


def main_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👛 Мои кошельки", callback_data="wallets"),
            InlineKeyboardButton(text="📊 Позиции", callback_data="positions"),
        ],
        [
            InlineKeyboardButton(text="🐳 Whale Consensus", callback_data="consensus"),
            InlineKeyboardButton(text="📈 Статистика", callback_data="stats"),
        ],
        [
            InlineKeyboardButton(text="🕘 История", callback_data="history"),
            InlineKeyboardButton(text="⚙️ Настройки", callback_data="settings"),
        ],
        [InlineKeyboardButton(text="🔄 Обновить данные", callback_data="refresh")]
    ])


def back_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Главное меню", callback_data="home")]
    ])


def short_addr(address: str) -> str:
    return f"{address[:8]}…{address[-6:]}"


def money(value) -> str:
    try:
        return f"${float(value):,.2f}"
    except Exception:
        return "$0.00"


def fmt_num(value) -> str:
    try:
        return f"{float(value):,.6f}".rstrip("0").rstrip(".")
    except Exception:
        return str(value)


async def safe_edit(call: CallbackQuery, text: str, markup=None):
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except TelegramAPIError:
        await call.message.answer(text, reply_markup=markup)


@dp.message(CommandStart())
async def start(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ закрыт.")
        return
    await message.answer(
        "🐳 <b>WHALE AI 2.0</b>\n\n"
        "Панель мониторинга кошельков Hyperliquid.\n"
        "Уведомления: новые LONG, новые SHORT, полное закрытие и совпадения китов.\n"
        "Увеличения и частичные сокращения сохраняются в истории без уведомлений.",
        reply_markup=main_keyboard()
    )


@dp.message(Command("add_wallet"))
async def add_wallet(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2 or not ADDRESS_RE.match(parts[1]):
        await message.answer(
            "Формат:\n<code>/add_wallet 0xАДРЕС Название</code>\n"
            "Название необязательно."
        )
        return
    address = parts[1].lower()
    label = parts[2] if len(parts) > 2 else short_addr(address)
    if db.wallet_exists(address):
        await message.answer("Этот кошелёк уже добавлен.")
        return
    try:
        state = await api.clearinghouse_state(address)
    except Exception as e:
        log.exception("Wallet validation failed")
        await message.answer(f"Не удалось получить данные Hyperliquid: <code>{str(e)[:250]}</code>")
        return
    db.add_wallet(address, label)
    # First observation is a baseline; existing positions do not trigger alerts.
    positions = api.parse_positions(state)
    db.replace_positions(address, positions)
    await message.answer(
        f"✅ Кошелёк добавлен: <b>{label}</b>\n"
        f"<code>{short_addr(address)}</code>\n"
        f"Текущих позиций обнаружено: {len(positions)}.\n"
        "Первичный снимок сохранён без уведомлений.",
        reply_markup=main_keyboard()
    )


@dp.message(Command("remove_wallet"))
async def remove_wallet(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: <code>/remove_wallet ID</code>. ID смотри в разделе «Мои кошельки».")
        return
    if db.remove_wallet(int(parts[1])):
        await message.answer("🗑 Кошелёк удалён.")
    else:
        await message.answer("Кошелёк с таким ID не найден.")


@dp.message(Command("threshold"))
async def threshold(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) != 2:
        await message.answer(f"Текущий минимальный размер позиции: {money(db.get_setting('min_position_usd', DEFAULT_MIN_POSITION_USD))}\nИзменить: <code>/threshold 25000</code>")
        return
    try:
        value = float(parts[1].replace(",", "."))
        if value < 0:
            raise ValueError()
        db.set_setting("min_position_usd", value)
        await message.answer(f"✅ Минимальный размер позиции: {money(value)}")
    except ValueError:
        await message.answer("Укажите положительное число, например <code>/threshold 25000</code>.")


@dp.message(Command("consensus"))
async def consensus_settings(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) == 1:
        await message.answer(
            f"Сейчас: от {db.get_setting('consensus_min_wallets', CONSENSUS_MIN_WALLETS)} кошельков "
            f"за {db.get_setting('consensus_window_minutes', CONSENSUS_WINDOW_MINUTES)} минут.\n"
            "Изменить: <code>/consensus 3 15</code>"
        )
        return
    try:
        count = int(parts[1])
        window = int(parts[2]) if len(parts) > 2 else CONSENSUS_WINDOW_MINUTES
        if count < 2 or window < 1:
            raise ValueError()
        db.set_setting("consensus_min_wallets", count)
        db.set_setting("consensus_window_minutes", window)
        await message.answer(f"✅ Consensus: {count}+ кошельков за {window} минут.")
    except ValueError:
        await message.answer("Формат: <code>/consensus 2 15</code>")


@dp.callback_query(F.data == "home")
async def home(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ закрыт", show_alert=True)
        return
    await safe_edit(call, "🐳 <b>WHALE AI 2.0</b>\n\nВыбери раздел:", main_keyboard())
    await call.answer()


@dp.callback_query(F.data == "wallets")
async def wallets(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    rows = db.get_wallets()
    lines = ["👛 <b>МОИ КОШЕЛЬКИ</b>\n"]
    if not rows:
        lines.append("Пока нет добавленных кошельков.")
    else:
        for wid, address, label, active, added_at in rows:
            status = "🟢" if active else "⏸"
            lines.append(f"{status} <b>#{wid} {label}</b>\n<code>{short_addr(address)}</code>\n")
    lines.append("\nДобавить: <code>/add_wallet 0xАДРЕС Название</code>\nУдалить: <code>/remove_wallet ID</code>")
    await safe_edit(call, "\n".join(lines), back_keyboard())
    await call.answer()


@dp.callback_query(F.data == "positions")
async def positions(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    rows = db.get_all_positions()
    lines = ["📊 <b>ОТКРЫТЫЕ ПОЗИЦИИ</b>\n"]
    if not rows:
        lines.append("Открытых позиций пока нет.")
    else:
        for label, address, coin, szi, notional, entry, pnl in rows[:60]:
            side = "LONG 🟢" if float(szi) > 0 else "SHORT 🔴"
            lines.append(
                f"<b>{coin} · {side}</b>\n"
                f"Кошелёк: {label} ({short_addr(address)})\n"
                f"Размер: {fmt_num(abs(float(szi)))} | {money(notional)}\n"
                f"Вход: {entry or '—'} | Нереализованный PnL: {money(pnl)}\n"
            )
    await safe_edit(call, "\n".join(lines)[:3900], back_keyboard())
    await call.answer()


@dp.callback_query(F.data == "consensus")
async def consensus(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    rows = db.get_recent_consensus()
    lines = ["🐳 <b>WHALE CONSENSUS</b>\n"]
    if not rows:
        lines.append("Пока нет зафиксированных совпадений.")
    else:
        for coin, side, count, volume, created in rows:
            lines.append(f"<b>{coin} · {side}</b>\nКошельков: {count} | Объём новых позиций: {money(volume)}\n{created}\n")
    lines.append("\nПорог: /consensus 2 15")
    await safe_edit(call, "\n".join(lines), back_keyboard())
    await call.answer()


@dp.callback_query(F.data == "stats")
async def stats(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    data = db.get_stats()
    text = (
        "📈 <b>СТАТИСТИКА WHALE AI</b>\n\n"
        f"Отслеживаемых кошельков: <b>{data['wallets']}</b>\n"
        f"Открытых позиций: <b>{data['positions']}</b>\n"
        f"LONG: <b>{data['longs']}</b> | SHORT: <b>{data['shorts']}</b>\n"
        f"Событий за 24 часа: <b>{data['events_24h']}</b>\n"
        f"Открытий за 24 часа: <b>{data['opens_24h']}</b>\n"
        f"Полных закрытий за 24 часа: <b>{data['closes_24h']}</b>\n"
        f"Совпадений китов: <b>{data['consensus']}</b>\n"
        f"Суммарный номинал открытых позиций: <b>{money(data['notional'])}</b>"
    )
    await safe_edit(call, text, back_keyboard())
    await call.answer()


@dp.callback_query(F.data == "history")
async def history(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    rows = db.get_history(20)
    lines = ["🕘 <b>ПОСЛЕДНИЕ СОБЫТИЯ</b>\n"]
    if not rows:
        lines.append("История пока пустая.")
    else:
        for created, label, coin, event, side, size, usd in rows:
            emoji = "🟢" if side == "LONG" else "🔴" if side == "SHORT" else "⚪"
            lines.append(f"{emoji} <b>{event} {coin} {side or ''}</b>\n{label} · {fmt_num(size)} · {money(usd)}\n{created}\n")
    await safe_edit(call, "\n".join(lines)[:3900], back_keyboard())
    await call.answer()


@dp.callback_query(F.data == "settings")
async def settings(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    min_usd = db.get_setting("min_position_usd", DEFAULT_MIN_POSITION_USD)
    cmin = db.get_setting("consensus_min_wallets", CONSENSUS_MIN_WALLETS)
    cwin = db.get_setting("consensus_window_minutes", CONSENSUS_WINDOW_MINUTES)
    text = (
        "⚙️ <b>НАСТРОЙКИ</b>\n\n"
        f"Минимальный размер новой позиции: <b>{money(min_usd)}</b>\n"
        f"Consensus: <b>{cmin}+ кошельков</b> за <b>{cwin} мин.</b>\n\n"
        "Команды:\n"
        "<code>/threshold 25000</code> — минимальный номинал позиции\n"
        "<code>/consensus 2 15</code> — число кошельков и окно в минутах\n\n"
        "Уведомления об увеличениях и частичных сокращениях отключены.\n"
        "Открытия, полные закрытия и consensus включены."
    )
    await safe_edit(call, text, back_keyboard())
    await call.answer()


@dp.callback_query(F.data == "refresh")
async def refresh(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    await call.answer("Обновляю данные…")
    await run_single_poll()
    await safe_edit(call, "✅ Данные обновлены.\n\nВыбери раздел:", main_keyboard())


async def notify_open(wallet, position):
    wid, address, label, active, added_at = wallet
    coin = position["coin"]
    side = "LONG" if position["szi"] > 0 else "SHORT"
    emoji = "🟢" if side == "LONG" else "🔴"
    text = (
        f"🐳 <b>WHALE AI · НОВОЕ ОТКРЫТИЕ</b>\n"
        f"{emoji} <b>{side}</b>\n\n"
        f"Монета: <b>{coin}</b>\n"
        f"Размер позиции: <b>{money(position['notional'])}</b>\n"
        f"Количество: <b>{fmt_num(abs(position['szi']))}</b>\n"
        f"Цена входа: <b>{position['entry'] or '—'}</b>\n"
        f"Кошелёк: <b>{label}</b>\n<code>{address}</code>"
    )
    await bot.send_message(ADMIN_ID, text)


async def notify_close(wallet, old_position):
    wid, address, label, active, added_at = wallet
    side = "LONG" if old_position["szi"] > 0 else "SHORT"
    text = (
        f"🐳 <b>WHALE AI · ПОЗИЦИЯ ПОЛНОСТЬЮ ЗАКРЫТА</b>\n"
        f"⚪ <b>{side} ЗАКРЫТ</b>\n\n"
        f"Монета: <b>{old_position['coin']}</b>\n"
        f"Последний размер: <b>{money(old_position['notional'])}</b>\n"
        f"Количество: <b>{fmt_num(abs(old_position['szi']))}</b>\n"
        f"Кошелёк: <b>{label}</b>\n<code>{address}</code>"
    )
    await bot.send_message(ADMIN_ID, text)


async def notify_consensus(event):
    coin, side, wallet_count, volume, labels = event
    emoji = "🟢" if side == "LONG" else "🔴"
    text = (
        f"🐳 <b>WHALE CONSENSUS · СОВПАДЕНИЕ КИТОВ</b>\n"
        f"{emoji} <b>{coin} · {side}</b>\n\n"
        f"Новых позиций в одном направлении: <b>{wallet_count}</b>\n"
        f"Суммарный номинал новых позиций: <b>{money(volume)}</b>\n"
        f"Кошельки: {', '.join(labels)}\n\n"
        "Это совпадение действий отслеживаемых адресов, а не гарантия движения цены."
    )
    await bot.send_message(ADMIN_ID, text)


async def process_wallet(wallet):
    wid, address, label, active, added_at = wallet
    if not active:
        return
    state = await api.clearinghouse_state(address)
    new_positions = api.parse_positions(state)
    old_positions = db.get_positions_for_wallet(address)
    old_map = {p["coin"]: p for p in old_positions}
    new_map = {p["coin"]: p for p in new_positions}
    min_usd = float(db.get_setting("min_position_usd", DEFAULT_MIN_POSITION_USD))
    opened_events = []

    # New positions and side flips.
    for coin, newp in new_map.items():
        oldp = old_map.get(coin)
        if oldp is None:
            db.log_event(address, label, coin, "OPEN", "LONG" if newp["szi"] > 0 else "SHORT", newp["szi"], newp["notional"])
            if newp["notional"] >= min_usd:
                await notify_open(wallet, newp)
                opened_events.append((coin, "LONG" if newp["szi"] > 0 else "SHORT", newp["notional"], label, address))
        elif oldp["szi"] * newp["szi"] < 0:
            # Direction reversal: old side closed and new side opened.
            db.log_event(address, label, coin, "CLOSE", "LONG" if oldp["szi"] > 0 else "SHORT", oldp["szi"], oldp["notional"])
            await notify_close(wallet, oldp)
            db.log_event(address, label, coin, "OPEN", "LONG" if newp["szi"] > 0 else "SHORT", newp["szi"], newp["notional"])
            if newp["notional"] >= min_usd:
                await notify_open(wallet, newp)
                opened_events.append((coin, "LONG" if newp["szi"] > 0 else "SHORT", newp["notional"], label, address))
        else:
            # Position size/value changed; keep it in the current snapshot and history silently.
            if abs(newp["szi"] - oldp["szi"]) > 1e-12:
                db.log_event(address, label, coin, "CHANGE", "LONG" if newp["szi"] > 0 else "SHORT", newp["szi"], newp["notional"])

    # Any old coin absent from the new snapshot is fully closed.
    for coin, oldp in old_map.items():
        if coin not in new_map:
            db.log_event(address, label, coin, "CLOSE", "LONG" if oldp["szi"] > 0 else "SHORT", oldp["szi"], oldp["notional"])
            await notify_close(wallet, oldp)

    db.replace_positions(address, new_positions)
    for event in opened_events:
        db.add_consensus_event(*event)


async def run_single_poll():
    wallets = db.get_wallets(active_only=True)
    for wallet in wallets:
        try:
            await process_wallet(wallet)
        except Exception:
            log.exception("Polling failed for %s", wallet[1])
            await asyncio.sleep(1)
    await check_consensus()


async def check_consensus():
    window = int(db.get_setting("consensus_window_minutes", CONSENSUS_WINDOW_MINUTES))
    minimum = int(db.get_setting("consensus_min_wallets", CONSENSUS_MIN_WALLETS))
    events = db.get_consensus_candidates(window)
    # Group by coin + direction and count distinct wallet addresses.
    grouped = {}
    for coin, side, usd, label, address, event_time in events:
        grouped.setdefault((coin, side), {})
        grouped[(coin, side)][address] = (usd, label)
    for (coin, side), members in grouped.items():
        if len(members) >= minimum:
            signature = f"{coin}:{side}:" + ",".join(sorted(members.keys()))
            if db.mark_consensus_sent(signature):
                volume = sum(item[0] for item in members.values())
                await notify_consensus((coin, side, len(members), volume, [v[1] for v in members.values()]))


async def monitor_loop():
    while True:
        try:
            await run_single_poll()
        except Exception:
            log.exception("Monitor loop error")
        await asyncio.sleep(POLL_SECONDS)


async def main():
    global api

    db.init()
    # Здесь уже работает asyncio event loop — безопасно создавать aiohttp-сессию.
    api = HyperliquidAPI()
    log.info("YEESCAN starting")

    monitor_task = asyncio.create_task(monitor_loop())
    try:
        await dp.start_polling(bot)
    finally:
        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass
        if api is not None:
            await api.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
