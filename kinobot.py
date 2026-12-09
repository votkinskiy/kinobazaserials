import os
import asyncio
import logging
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, CommandObject
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
STORAGE_CHANNEL_ID = -1005965413851  # ID закрытого канала-базы с видео

# Если нужна проверка подписки на витрину — заполните обе строки ниже.
# Если проверка НЕ нужна — оставьте MAIN_CHANNEL_ID = None
MAIN_CHANNEL_ID = None               # Например: -1009876543210
MAIN_CHANNEL_URL = "https://t.me/ваш_канал_витрина"

DELETE_AFTER_SECONDS = 7200          # Удалить видео через 30 минут (для теста поставьте 20)
# =============================================

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


async def is_subscribed(user_id: int) -> bool:
    if not MAIN_CHANNEL_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id=MAIN_CHANNEL_ID, user_id=user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception as e:
        logging.error(f"Ошибка проверки подписки (проверьте, что бот админ в витрине): {e}")
        return False


async def delete_later(chat_id: int, message_ids: list[int], delay: int):
    await asyncio.sleep(delay)
    for msg_id in message_ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass


async def send_protected_video(chat_id: int, video_msg_id: int, label: str = ""):
    try:
        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=video_msg_id,
            protect_content=True  # Запрет пересылки, сохранения и скриншотов
        )
        prefix = f"{label} — " if label else ""
        minutes = max(1, DELETE_AFTER_SECONDS // 60)
        notice = await bot.send_message(
            chat_id=chat_id,
            text=f"{prefix}приятного просмотра! Видео автоматически удалится через {minutes} мин."
        )
        asyncio.create_task(
            delete_later(chat_id, [sent_video.message_id, notice.message_id], DELETE_AFTER_SECONDS)
        )
    except Exception as e:
        logging.error(f"Ошибка отправки видео {video_msg_id}: {e}")
        await bot.send_message(chat_id=chat_id, text="Видео не найдено или временно недоступно.")


async def handle_content(chat_id: int, user_id: int, arg: str):
    # 1. Проверяем подписку, если включена
    if not await is_subscribed(user_id):
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📢 Подписаться на канал", url=MAIN_CHANNEL_URL)],
            [InlineKeyboardButton(text="✅ Я подписался", callback_data=f"check:{arg}")]
        ])
        await bot.send_message(
            chat_id=chat_id,
            text="Чтобы смотреть фильмы и сериалы, сначала подпишитесь на наш основной канал:",
            reply_markup=kb
        )
        return

    # 2. Выдача одного фильма: ссылка вида ?start=m_15 или ?start=film_15
    if arg.startswith(("m_", "film_")):
        try:
            msg_id = int(arg.split("_")[1])
        except (IndexError, ValueError):
            await bot.send_message(chat_id=chat_id, text="Некорректная ссылка на фильм.")
            return
        await send_protected_video(chat_id, msg_id)

    # 3. Меню сериала: ссылка вида ?start=s_20_25 (сообщения с 20 по 25 включительно)
    elif arg.startswith("s_"):
        try:
            _, start_str, end_str = arg.split("_")
            start_id, end_id = int(start_str), int(end_str)
            if start_id > end_id or (end_id - start_id) > 100:
                raise ValueError
        except ValueError:
            await bot.send_message(chat_id=chat_id, text="Некорректная ссылка на сериал.")
            return

        builder = InlineKeyboardBuilder()
        for idx, msg_id in enumerate(range(start_id, end_id + 1), start=1):
            builder.button(text=f"Серия {idx}", callback_data=f"ep:{msg_id}:{idx}")
        builder.adjust(3)  # По 3 кнопки в ряд

        await bot.send_message(
            chat_id=chat_id,
            text="Выберите серию для просмотра:",
            reply_markup=builder.as_markup()
        )
    else:
        await bot.send_message(chat_id=chat_id, text="Откройте фильм или сериал по кнопке в нашем канале.")


@dp.message(CommandStart(deep_link=True))
async def start_with_arg(message: Message, command: CommandObject):
    await handle_content(message.chat.id, message.from_user.id, command.args)


@dp.message(CommandStart())
async def start_empty(message: Message):
    await message.answer("Выберите нужный фильм или сериал в нашем основном канале и нажмите «Смотреть».")


@dp.callback_query(F.data.startswith("check:"))
async def check_sub_callback(callback: CallbackQuery):
    arg = callback.data.split(":", 1)[1]
    if await is_subscribed(callback.from_user.id):
        await callback.message.delete()
        await handle_content(callback.message.chat.id, callback.from_user.id, arg)
    else:
        await callback.answer("Вы ещё не подписались на канал!", show_alert=True)


@dp.callback_query(F.data.startswith("ep:"))
async def episode_callback(callback: CallbackQuery):
    _, msg_id_str, ep_num = callback.data.split(":")
    if not await is_subscribed(callback.from_user.id):
        await callback.answer("Для просмотра нужно быть подписанным на основной канал.", show_alert=True)
        return
    await callback.answer(f"Загружаю {ep_num} серию...")
    await send_protected_video(callback.message.chat.id, int(msg_id_str), label=f"Серия {ep_num}")


async def main():
    logging.basicConfig(level=logging.INFO)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
