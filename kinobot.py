import asyncio
import json
import logging
import os
from collections import defaultdict
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
STORAGE_CHANNEL_ID = -1005965413851  # ID закрытого канала-базы с видео
ADMIN_IDS = {977311156}              # Ваш Telegram ID (можно несколько через запятую)

# Если нужна проверка подписки на витрину — заполните обе строки ниже.
# Если проверка НЕ нужна — оставьте MAIN_CHANNEL_ID = None
MAIN_CHANNEL_ID = None
MAIN_CHANNEL_URL = "https://t.me/ваш_канал_витрина"

DELETE_AFTER_SECONDS = 86400         # Удалить видео через 24 часа

DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "series.json"

router = Router()
# =============================================

# Храним ID только текстовых сообщений, меню и команд пользователя.
# Видео сюда НЕ добавляются — они удаляются строго по своему таймеру.
service_messages: dict[int, list[int]] = defaultdict(list)
SERIES_CACHE: dict[str, list[int]] = {}


def load_series_db() -> dict[str, list[int]]:
    if DB_PATH.exists():
        try:
            data = json.loads(DB_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                SERIES_CACHE.clear()
                SERIES_CACHE.update({k: list(v) for k, v in data.items() if isinstance(v, list)})
                return {k: list(v) for k, v in SERIES_CACHE.items()}
        except (json.JSONDecodeError, OSError) as exc:
            logging.error("Ошибка чтения %s: %s", DB_PATH, exc)
    return {k: list(v) for k, v in SERIES_CACHE.items()}


def save_series_db(data: dict[str, list[int]]) -> None:
    SERIES_CACHE.clear()
    SERIES_CACHE.update({k: list(v) for k, v in data.items()})
    DB_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logging.info("База сохранена в %s (сериалов: %d)", DB_PATH, len(data))


def parse_episode_tokens(raw_text: str) -> list[int]:
    """Разбирает ID серий из строки вида '10-14 18-19 25' или '10-14_18-19'."""
    tokens = raw_text.replace("_", " ").replace(",", " ").split()
    ids: list[int] = []
    for token in tokens:
        if "-" in token:
            bounds = token.split("-")
            if len(bounds) == 2 and bounds[0].isdigit() and bounds[1].isdigit():
                start, end = int(bounds[0]), int(bounds[1])
                if start <= end and (end - start) <= 200:
                    ids.extend(range(start, end + 1))
                    continue
            return []
        elif token.isdigit():
            ids.append(int(token))
        else:
            return []
    return ids


async def safe_delete(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


async def clear_old_messages(bot: Bot, chat_id: int) -> None:
    msg_ids = service_messages.pop(chat_id, [])
    for msg_id in msg_ids:
        await safe_delete(bot, chat_id, msg_id)


async def send_service_text(
    bot: Bot, chat_id: int, text: str, reply_markup=None
) -> Message:
    msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
    service_messages[chat_id].append(msg.message_id)
    return msg


async def delete_video_later(
    bot: Bot, chat_id: int, message_id: int, delay: int
) -> None:
    await asyncio.sleep(delay)
    await safe_delete(bot, chat_id, message_id)


def parse_start_arg(arg: str) -> tuple[str, list[int]]:
    """Поддержка постоянных кодов из series.json и всех старых форматов ссылок."""
    clean = arg.strip().lower()

    # 1. Постоянный код сериала из series.json
    series_db = load_series_db()
    if clean in series_db and series_db[clean]:
        return "series", series_db[clean]

    # 2. Одиночный фильм: m_15 или film_15
    for prefix in ("m_", "film_"):
        if clean.startswith(prefix):
            val = clean[len(prefix):]
            if val.isdigit():
                return "movie", [int(val)]
            return "invalid", []

    # 3. Сериал по диапазонам: s_20_25 или s_10-14_18-19
    if clean.startswith("s_"):
        body = clean[2:]
        parts = [p for p in body.split("_") if p]
        if "-" not in body and len(parts) == 2 and all(p.isdigit() for p in parts):
            start, end = int(parts[0]), int(parts[1])
            if start <= end and (end - start) <= 100:
                return "series", list(range(start, end + 1))
            return "invalid", []

        ids = parse_episode_tokens(body)
        if ids and len(ids) <= 200:
            return "series", ids
        return "invalid", []

    # 4. Просто число: 15
    if clean.isdigit():
        return "movie", [int(clean)]

    return "invalid", []


# ===================== АДМИН-КОМАНДЫ =====================

@router.message(Command("add"))
async def admin_add_series(message: Message, command: CommandObject, bot: Bot) -> None:
    """Создаёт сериал или дописывает новые серии: /add код 10-14 18-19"""
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return

    if not command.args:
        await message.answer(
            "Формат: /add код_сериала ID_серий\n"
            "Пример 1: /add serial1 10-14\n"
            "Пример 2 (дописать серии): /add serial1 18-19 25"
        )
        return

    parts = command.args.strip().split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Укажите код сериала и ID серий. Пример: /add serial1 10-14")
        return

    code = parts[0].lower()
    if not all(ch.isalnum() or ch in "_-" for ch in code):
        await message.answer("Код сериала может содержать только латинские буквы, цифры, _ и -.")
        return

    new_ids = parse_episode_tokens(parts[1])
    if not new_ids:
        await message.answer("Не удалось распознать ID серий. Пример: 10-14 или 18 19 20")
        return

    db = load_series_db()
    existing = db.get(code, [])
    added = 0
    for msg_id in new_ids:
        if msg_id not in existing:
            existing.append(msg_id)
            added += 1

    db[code] = existing
    try:
        save_series_db(db)
    except OSError as exc:
        await message.answer(f"Ошибка сохранения {DB_PATH}: {exc}")
        return

    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start={code}"
    await message.answer(
        f"Готово! Сериал: {code}\n"
        f"Добавлено серий: {added} (всего в базе: {len(existing)})\n"
        f"Постоянная ссылка для канала:\n{link}"
    )


@router.message(Command("list"))
async def admin_list_series(message: Message, bot: Bot) -> None:
    """Показывает все сохранённые сериалы и их ссылки."""
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return

    db = load_series_db()
    if not db:
        await message.answer("База сериалов пока пуста. Добавьте первый через /add код 10-14")
        return

    me = await bot.get_me()
    lines = ["Сохранённые сериалы:"]
    for code, ids in db.items():
        lines.append(f"• {code} ({len(ids)} сер.) — https://t.me/{me.username}?start={code}")
    await message.answer("\n".join(lines))


@router.message(Command("del"))
async def admin_del_series(message: Message, command: CommandObject) -> None:
    """Удаляет сериал из базы: /del код_сериала"""
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return

    if not command.args:
        await message.answer("Формат: /del код_сериала")
        return

    code = command.args.strip().lower()
    db = load_series_db()
    if code not in db:
        await message.answer(f"Сериал «{code}» не найден в базе.")
        return

    del db[code]
    try:
        save_series_db(db)
    except OSError as exc:
        await message.answer(f"Ошибка сохранения {DB_PATH}: {exc}")
        return

    await message.answer(f"Сериал «{code}» удалён из базы.")


# ===================== ПОЛЬЗОВАТЕЛЬСКИЕ ХЕНДЛЕРЫ =====================

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, bot: Bot) -> None:
    chat_id = message.chat.id

    await clear_old_messages(bot, chat_id)
    service_messages[chat_id].append(message.message_id)

    args = command.args
    if not args:
        await send_service_text(
            bot,
            chat_id,
            "Привет! Выберите фильм или сериал в основном канале и нажмите кнопку под постом.",
        )
        return

    content_type, ids = parse_start_arg(args)
    if content_type == "invalid" or not ids:
        await send_service_text(
            bot, chat_id, "Некорректная ссылка. Попробуйте перейти из канала ещё раз."
        )
        return

    minutes = max(1, DELETE_AFTER_SECONDS // 60)

    if content_type == "movie":
        try:
            sent_video = await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=STORAGE_CHANNEL_ID,
                message_id=ids[0],
                protect_content=True,
            )
            asyncio.create_task(
                delete_video_later(bot, chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
            )
            await send_service_text(
                bot,
                chat_id,
                f"Приятного просмотра! Видео автоматически удалится через {minutes} мин.",
            )
        except TelegramBadRequest:
            await send_service_text(
                bot, chat_id, "Файл не найден в базе. Возможно, он был удалён."
            )
        return

    builder = InlineKeyboardBuilder()
    for index, msg_id in enumerate(ids, start=1):
        builder.button(text=f"Серия {index}", callback_data=f"ep_{msg_id}")
    builder.adjust(3)

    await send_service_text(
        bot,
        chat_id,
        f"Выберите серию (каждое видео автоматически удалится через {minutes} мин.):",
        reply_markup=builder.as_markup(),
    )


@router.callback_query(F.data.startswith("ep_"))
async def handle_episode(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.message or not callback.data:
        return

    raw_id = callback.data.split("_", maxsplit=1)[1]
    if not raw_id.isdigit():
        await callback.answer("Некорректный ID серии.", show_alert=True)
        return

    chat_id = callback.message.chat.id
    msg_id = int(raw_id)
    minutes = max(1, DELETE_AFTER_SECONDS // 60)

    try:
        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=msg_id,
            protect_content=True,
        )
        asyncio.create_task(
            delete_video_later(bot, chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
        )
        await callback.answer(f"Серия отправлена! Удалится через {minutes} мин.")
    except TelegramBadRequest:
        await callback.answer("Серия не найдена в базе.", show_alert=True)


@router.message()
async def handle_other_messages(message: Message, bot: Bot) -> None:
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    service_messages[chat_id].append(message.message_id)
    await send_service_text(
        bot,
        chat_id,
        "Используйте кнопки в канале-витрине, чтобы открыть нужный фильм или сериал.",
    )


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise ValueError("Не задана переменная окружения BOT_TOKEN")

    load_series_db()

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

if __name__ == "__main__":
    asyncio.run(main())
