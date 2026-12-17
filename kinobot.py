import os
import asyncio
from collections import defaultdict
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import Message

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
STORAGE_CHANNEL_ID = -1005965413851  # ID закрытого канала-базы с видео

# Если нужна проверка подписки на витрину — заполните обе строки ниже.
# Если проверка НЕ нужна — оставьте MAIN_CHANNEL_ID = None
MAIN_CHANNEL_ID = None               # Например: -1009876543210
MAIN_CHANNEL_URL = "https://t.me/ваш_канал_витрина"

DELETE_AFTER_SECONDS = 86400          # Удалить видео через 30 минут (для теста поставьте 20)
# =============================================

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


service_messages: dict[int, list[int]] = defaultdict(list)


async def safe_delete(chat_id: int, message_id: int) -> None:
    """Удаляет сообщение и игнорирует ошибку, если оно уже удалено."""
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


async def clear_old_messages(chat_id: int) -> None:
    """Удаляет все предыдущие не-видео сообщения в чате."""
    msg_ids = service_messages.pop(chat_id, [])
    for msg_id in msg_ids:
        await safe_delete(chat_id, msg_id)


async def send_service_text(chat_id: int, text: str) -> Message:
    """Отправляет текст и запоминает его ID для удаления при следующем действии."""
    msg = await bot.send_message(chat_id=chat_id, text=text)
    service_messages[chat_id].append(msg.message_id)
    return msg


async def delete_video_later(chat_id: int, message_id: int, delay: int) -> None:
    """Отдельный таймер автоудаления для каждого отправленного видео."""
    await asyncio.sleep(delay)
    await safe_delete(chat_id, message_id)


def parse_message_ids(arg: str) -> list[int]:
    """Разбирает один ID ('15') или диапазон серий ('15-20' / '15_20')."""
    if "-" in arg or "_" in arg:
        sep = "-" if "-" in arg else "_"
        parts = arg.split(sep, maxsplit=1)
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            start, end = int(parts[0]), int(parts[1])
            if start <= end and (end - start) <= 50:
                return list(range(start, end + 1))
    elif arg.isdigit():
        return [int(arg)]
    return []


@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject) -> None:
    chat_id = message.chat.id

    # 1. Удаляем все прошлые текстовые сообщения бота и команды пользователя
    await clear_old_messages(chat_id)

    # Запоминаем текущую команду /start, чтобы удалить её при следующем запросе
    service_messages[chat_id].append(message.message_id)

    args = command.args
    if not args:
        await send_service_text(
            chat_id,
            "Привет! Выберите фильм или сериал в основном канале и нажмите кнопку под постом.",
        )
        return

    video_ids = parse_message_ids(args)
    if not video_ids:
        await send_service_text(chat_id, "Некорректная ссылка. Попробуйте перейти из канала ещё раз.")
        return

    sent_count = 0
    for msg_id in video_ids:
        try:
            # 2. Копируем видео с защитой от пересылки и НЕ добавляем в service_messages
            sent_video = await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=STORAGE_CHANNEL_ID,
                message_id=msg_id,
                protect_content=True,
            )
            # 3. Запускаем независимый таймер удаления для этого видео
            asyncio.create_task(
                delete_video_later(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
            )
            sent_count += 1
            if len(video_ids) > 1:
                await asyncio.sleep(0.3)
        except TelegramBadRequest:
            continue

    if sent_count > 0:
        minutes = max(1, DELETE_AFTER_SECONDS // 60)
        await send_service_text(
            chat_id,
            f"Приятного просмотра! Видео автоматически удалится через {minutes} мин.",
        )
    else:
        await send_service_text(chat_id, "Файл не найден в базе. Возможно, он был удалён.")


@dp.message()
async def handle_other_messages(message: Message) -> None:
    """Любой обычный текст от пользователя также очищает старые служебные сообщения."""
    chat_id = message.chat.id
    await clear_old_messages(chat_id)
    service_messages[chat_id].append(message.message_id)
    await send_service_text(
        chat_id,
        "Используйте кнопки в канале-витрине, чтобы открыть нужный фильм или сериал.",
    )


async def main() -> None:
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())


if __name__ == "__main__":
    asyncio.run(main())
