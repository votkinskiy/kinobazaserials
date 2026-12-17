import os
import asyncio
from collections import defaultdict
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
STORAGE_CHANNEL_ID = -1005965413851  # ID закрытого канала-базы с видео

# Если нужна проверка подписки на витрину — заполните обе строки ниже.
# Если проверка НЕ нужна — оставьте MAIN_CHANNEL_ID = None
MAIN_CHANNEL_ID = None               # Например: -1009876543210
MAIN_CHANNEL_URL = "https://t.me/ваш_канал_витрина"

DELETE_AFTER_SECONDS = 86400          # Удалить видео через 30 минут (для теста поставьте 20)
router = Router()
# =============================================

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


service_messages: dict[int, list[int]] = defaultdict(list)


async def safe_delete(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


async def clear_old_messages(bot: Bot, chat_id: int) -> None:
    """Удаляет все предыдущие текстовые сообщения, меню и команды, не трогая видео."""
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
    """
    Поддерживает форматы:
    - m_15, film_15, 15 -> ("movie", [15])
    - s_20_25, s_20-25, 20_25, 20-25 -> ("series", [20, 21, 22, 23, 24, 25])
    """
    clean = arg.strip().lower()

    # Одиночный фильм: m_15 или film_15
    for prefix in ("m_", "film_"):
        if clean.startswith(prefix):
            val = clean[len(prefix):]
            if val.isdigit():
                return "movie", [int(val)]
            return "invalid", []

    # Сериал: s_20_25 или s_20-25
    if clean.startswith("s_"):
        raw_range = clean[2:].replace("-", "_")
        parts = raw_range.split("_")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            start, end = int(parts[0]), int(parts[1])
            if start <= end and (end - start) <= 100:
                return "series", list(range(start, end + 1))
        return "invalid", []

    # Просто число: 15
    if clean.isdigit():
        return "movie", [int(clean)]

    # Диапазон без префикса: 20_25 или 20-25
    raw_range = clean.replace("-", "_")
    parts = raw_range.split("_")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        start, end = int(parts[0]), int(parts[1])
        if start <= end and (end - start) <= 100:
            return "series", list(range(start, end + 1))

    return "invalid", []


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, bot: Bot) -> None:
    chat_id = message.chat.id

    # Удаляем старые тексты, старое меню серий и прошлую команду /start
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

    # Для сериала строим меню с кнопками серий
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
        # Видео отправляется и удаляется только по своему таймеру; меню остаётся, чтобы можно было выбрать следующую серию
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
    # Создаём Bot и Dispatcher внутри main(), чтобы избежать ошибки event loop при SIGTERM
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
