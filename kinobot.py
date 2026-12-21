import asyncio
import html
import logging
import os
import re
import sqlite3
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InputTextMessageContent,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import catalog as cat

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
STORAGE_CHANNEL_ID = -1005965413851  # ID закрытого канала-базы с видео
ADMIN_IDS = {977311156}              # Ваш Telegram ID (можно несколько через запятую)

# Проверка подписки на канал-витрину:
# Заполните ID и ссылку (бот должен быть админом в этом канале).
# Если проверка НЕ нужна — оставьте MAIN_CHANNEL_ID = None
MAIN_CHANNEL_ID = None               # Например: -1009876543210
MAIN_CHANNEL_URL = "https://t.me/ваш_канал_витрина"

# Настройки добровольной поддержки (донатов)
DONATE_STARS_AMOUNTS = [25, 50, 100, 250]  # Кнопки доната в Telegram Stars ([] чтобы скрыть)
# Реквизиты СБП берутся из переменной окружения SBP_DETAILS в Bothost:
DONATE_DETAILS = os.getenv("SBP_DETAILS", "").strip()

# Таймер автоудаления видео в секундах (максимум Telegram — 48 часов = 172800 сек.)
DELETE_AFTER_SECONDS = 86400         # 24 часа

VIDEO_COOLDOWN_SECONDS = 1.2         # Антиспам для выдачи видео (сек.)
NAV_COOLDOWN_SECONDS = 0.3           # Антиспам для навигации по меню (сек.)
REQUEST_COOLDOWN_SECONDS = 60        # Пауза между заявками в стол заказов (сек.)
SBP_COOLDOWN_SECONDS = 60            # Пауза между уведомлениями о переводе по СБП (сек.)
REVIEW_COOLDOWN_SECONDS = 30         # Пауза между отзывами (сек.)
BROADCAST_DELAY_SECONDS = 0.05       # Пауза между сообщениями при рассылке

router = Router()
# =============================================

BOT_USERNAME: str | None = None
last_click_ts: dict[int, float] = {}
last_request_ts: dict[int, float] = {}
last_sbp_ts: dict[int, float] = {}
last_review_ts: dict[int, float] = {}
USER_REQUEST_MODE: set[int] = set()
USER_SBP_MODE: set[int] = set()
USER_REVIEW_MODE: dict[int, str] = {}  # user_id -> code
# chat_id -> (menu_msg_id, code, voice_idx, season_idx)
active_menus: dict[int, tuple[int, str, int, int]] = {}
ADMIN_FORWARD_STATE: dict[int, dict] = {}
PENDING_NOTIFY: dict[int, dict] = {}
PENDING_BROADCAST: dict[int, dict] = {}
BROADCAST_RUNNING = False


# ===================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ =====================

def check_cooldown(user_id: int, cooldown: float) -> bool:
    now = time.monotonic()
    last = last_click_ts.get(user_id, 0.0)
    if now - last < cooldown:
        return False
    last_click_ts[user_id] = now
    return True


def reset_user_modes(user_id: int) -> None:
    USER_REQUEST_MODE.discard(user_id)
    USER_SBP_MODE.discard(user_id)
    USER_REVIEW_MODE.pop(user_id, None)


def channel_url_or_none() -> str | None:
    if (
        MAIN_CHANNEL_URL
        and MAIN_CHANNEL_URL.startswith(("http://", "https://"))
        and "ваш_канал_витрина" not in MAIN_CHANNEL_URL
    ):
        return MAIN_CHANNEL_URL
    return None


def format_timer_text() -> str:
    if DELETE_AFTER_SECONDS >= 3600 and DELETE_AFTER_SECONDS % 3600 == 0:
        return f"{DELETE_AFTER_SECONDS // 3600} ч."
    return f"{max(1, DELETE_AFTER_SECONDS // 60)} мин."


def extract_poster_id(message: Message) -> str | None:
    if message.photo:
        return message.photo[-1].file_id
    if message.reply_to_message and message.reply_to_message.photo:
        return message.reply_to_message.photo[-1].file_id
    return None


def extract_forwarded_channel_msg(message: Message) -> tuple[int, int] | None:
    origin = getattr(message, "forward_origin", None)
    if origin is not None and getattr(origin, "type", None) == "channel":
        chat = getattr(origin, "chat", None)
        mid = getattr(origin, "message_id", None)
        if chat is not None and mid is not None:
            return int(chat.id), int(mid)
    fwd_chat = getattr(message, "forward_from_chat", None)
    fwd_mid = getattr(message, "forward_from_message_id", None)
    if fwd_chat is not None and fwd_mid is not None:
        return int(fwd_chat.id), int(fwd_mid)
    return None


async def get_bot_username(bot: Bot) -> str:
    global BOT_USERNAME
    if not BOT_USERNAME:
        me = await bot.get_me()
        BOT_USERNAME = me.username or ""
    return BOT_USERNAME


async def safe_delete_result(bot: Bot, chat_id: int, message_id: int) -> str:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        return "ok"
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
        return "retry"
    except (TelegramBadRequest, TelegramForbiddenError):
        return "drop"


async def clear_old_messages(bot: Bot, chat_id: int) -> None:
    active_menus.pop(chat_id, None)
    for msg_id in cat.pop_service_messages(chat_id):
        await safe_delete_result(bot, chat_id, msg_id)


async def send_service_text(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "HTML",
) -> Message:
    msg = await bot.send_message(
        chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode=parse_mode
    )
    cat.track_service_message(chat_id, msg.message_id)
    return msg


async def send_service_photo(
    bot: Bot,
    chat_id: int,
    photo: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "HTML",
) -> Message:
    msg = await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=caption,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )
    cat.track_service_message(chat_id, msg.message_id)
    return msg


async def notify_new_achievements(bot: Bot, chat_id: int, new_achs: list[str]) -> None:
    if not new_achs:
        return
    lines = ["🏅 <b>Открыта новая ачивка!</b>"]
    for aid in new_achs:
        emoji, title, desc = cat.ACHIEVEMENTS[aid]
        lines.append(f"• {emoji} <b>{title}</b> — {desc}")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="👤 Открыть профиль", callback_data="m:prof")]]
    )
    await send_service_text(bot, chat_id, "\n".join(lines), reply_markup=kb)


async def edit_card_message(
    callback: CallbackQuery,
    bot: Bot,
    text: str,
    markup: InlineKeyboardMarkup,
    keep_photo: bool = False,
) -> None:
    if not isinstance(callback.message, Message):
        return
    msg = callback.message
    if not keep_photo:
        active_menus.pop(msg.chat.id, None)

    if msg.photo:
        if keep_photo:
            try:
                await msg.edit_caption(caption=text, reply_markup=markup, parse_mode="HTML")
            except TelegramBadRequest:
                pass
        else:
            await safe_delete_result(bot, msg.chat.id, msg.message_id)
            await send_service_text(bot, msg.chat.id, text, reply_markup=markup)
    else:
        try:
            await msg.edit_text(text, reply_markup=markup, parse_mode="HTML")
        except TelegramBadRequest:
            pass


async def send_long_message(message: Message, lines: list[str], parse_mode: str | None = None) -> None:
    chunk: list[str] = []
    size = 0
    for line in lines:
        add_len = len(line) + 1
        if chunk and size + add_len > 3800:
            await message.answer("\n".join(chunk), parse_mode=parse_mode)
            chunk = [line]
            size = len(line)
        else:
            chunk.append(line)
            size += add_len
    if chunk:
        await message.answer("\n".join(chunk), parse_mode=parse_mode)


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if not MAIN_CHANNEL_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id=MAIN_CHANNEL_ID, user_id=user_id)
        status = member.status.value if hasattr(member.status, "value") else str(member.status)
        if status in ("creator", "administrator", "member"):
            return True
        if status == "restricted" and getattr(member, "is_member", False):
            return True
        return False
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logging.error("Ошибка проверки подписки на %s: %s", MAIN_CHANNEL_ID, exc)
        return True


async def send_subscribe_prompt(bot: Bot, chat_id: int, user_id: int, arg: str) -> None:
    cat.save_pending_start(user_id, arg)
    builder = InlineKeyboardBuilder()
    builder.button(text="📢 Подписаться на канал", url=MAIN_CHANNEL_URL)
    builder.button(text="✅ Проверить подписку", callback_data="chk_sub")
    builder.adjust(1)
    await send_service_text(
        bot,
        chat_id,
        "Для доступа к фильмам, сериалам и шоу подпишитесь на наш основной канал и нажмите «Проверить подписку».",
        reply_markup=builder.as_markup(),
    )


# ===================== ФОНОВЫЕ ЗАДАЧИ =====================

async def deletion_worker(bot: Bot) -> None:
    poll_interval = 5 if DELETE_AFTER_SECONDS < 120 else 15
    while True:
        try:
            conn = cat.get_db()
            rows = conn.execute(
                "SELECT id, chat_id, message_id FROM delete_queue WHERE delete_at <= ? ORDER BY delete_at ASC LIMIT 50",
                (time.time(),),
            ).fetchall()

            for row_id, chat_id, message_id in rows:
                res = await safe_delete_result(bot, chat_id, message_id)
                if res in ("ok", "drop"):
                    conn.execute("DELETE FROM delete_queue WHERE id = ?", (row_id,))
                    conn.commit()
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.error("Ошибка в deletion_worker: %s", exc)
        await asyncio.sleep(poll_interval)


async def send_with_retry(coro_factory) -> tuple[bool, bool]:
    try:
        await coro_factory()
        return True, False
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after + 0.5)
        try:
            await coro_factory()
            return True, False
        except TelegramForbiddenError:
            return False, True
        except Exception:
            return False, False
    except TelegramForbiddenError:
        return False, True
    except TelegramBadRequest:
        return False, False
    except Exception as exc:
        logging.warning("Ошибка при массовой отправке: %s", exc)
        return False, False


async def notify_subscribers(
    bot: Bot, code: str, voice: str, season: str, added_count: int
) -> tuple[int, int]:
    item = cat.load_catalog().get(code)
    if not item:
        return 0, 0
    subscribers = cat.get_series_subscribers(code)
    if not subscribers:
        return 0, 0

    is_show = item.get("type") == "show"
    title = html.escape(cat.format_title(code, item))
    extra = f"\n🎙 Озвучка: {html.escape(voice)}" if len(item.get("voices", {})) > 1 else ""
    extra += f"\n📂 Сезон {html.escape(season)} · добавлено {cat.ep_word(item, 'gen_pl')}: {added_count}"
    header = "🔔 <b>Новые выпуски!</b>" if is_show else "🔔 <b>Новые серии!</b>"
    btn_text = "▶️ Открыть шоу" if is_show else "▶️ Открыть сериал"
    text = f"{header}\n{cat.item_icon(item)} {title}{extra}"

    builder = InlineKeyboardBuilder()
    builder.button(text=btn_text, callback_data=f"open:{code}")
    markup = builder.as_markup()

    sent = blocked = 0
    for uid in subscribers:
        ok, is_blk = await send_with_retry(
            lambda u=uid: bot.send_message(chat_id=u, text=text, reply_markup=markup, parse_mode="HTML")
        )
        if ok:
            sent += 1
        elif is_blk:
            blocked += 1
            cat.mark_user_blocked(uid)
        await asyncio.sleep(BROADCAST_DELAY_SECONDS)
    return sent, blocked


async def run_broadcast(bot: Bot, admin_chat_id: int, draft: dict) -> None:
    global BROADCAST_RUNNING
    try:
        user_ids = cat.get_active_user_ids()
        sent = blocked = failed = 0
        for uid in user_ids:
            if draft["mode"] == "text":
                factory = lambda u=uid: bot.send_message(chat_id=u, text=draft["text"])
            else:
                factory = lambda u=uid: bot.copy_message(
                    chat_id=u, from_chat_id=draft["chat_id"], message_id=draft["msg_id"]
                )
            ok, is_blk = await send_with_retry(factory)
            if ok:
                sent += 1
            elif is_blk:
                blocked += 1
                cat.mark_user_blocked(uid)
            else:
                failed += 1
            await asyncio.sleep(BROADCAST_DELAY_SECONDS)

        await bot.send_message(
            chat_id=admin_chat_id,
            text=(
                "📣 Рассылка завершена.\n"
                f"• Доставлено: {sent}\n"
                f"• Заблокировали бота: {blocked}\n"
                f"• Других ошибок: {failed}"
            ),
        )
    finally:
        BROADCAST_RUNNING = False


# ===================== INLINE-РЕЖИМ (@bot запрос) =====================

@router.inline_query()
async def inline_search_handler(inline_query: InlineQuery, bot: Bot) -> None:
    cat.upsert_user(inline_query.from_user)
    username = await get_bot_username(bot)
    query = (inline_query.query or "").strip()
    matches = cat.search_catalog_items(query, limit=20)

    results = []
    fallback_articles = []
    kind_map = {"movie": "Фильм", "show": "Шоу", "series": "Сериал"}

    for code, item in matches:
        title = cat.format_title(code, item)
        icon = cat.item_icon(item)
        kind_label = kind_map.get(item["type"], "Сериал")
        extra_desc = ""
        if cat.is_episodic(item):
            extra_desc = f" · {cat.count_series_episodes(item)} {cat.ep_word(item, 'short')}"
        likes, dislikes = cat.get_rating_counts(code)
        rate_str = f" · 👍 {likes}" + (f" / 👎 {dislikes}" if dislikes else "") if (likes or dislikes) else ""

        deep_link = f"https://t.me/{username}?start={code}"
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="▶️ Смотреть в KINOBAZA", url=deep_link)]
            ]
        )
        caption = (
            f"{icon} <b>{html.escape(title)}</b>\n"
            f"Категория: {kind_label}{extra_desc}{rate_str}\n\n"
            "Смотрите бесплатно и без рекламы в <b>KINOBAZA</b> 🍿"
        )
        description = f"{kind_label}{extra_desc}{rate_str}"

        article = InlineQueryResultArticle(
            id=f"a_{code}",
            title=f"{icon} {title}",
            description=description,
            input_message_content=InputTextMessageContent(message_text=caption, parse_mode="HTML"),
            reply_markup=markup,
        )
        fallback_articles.append(article)

        if item.get("poster"):
            results.append(
                InlineQueryResultCachedPhoto(
                    id=f"p_{code}",
                    photo_file_id=item["poster"],
                    title=f"{icon} {title}",
                    description=description,
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
            )
        else:
            results.append(article)

    if not results:
        deep_link = f"https://t.me/{username}?start=menu"
        results.append(
            InlineQueryResultArticle(
                id="not_found",
                title="Ничего не найдено — открыть KINOBAZA",
                description="Перейти в бота и оставить заявку в стол заказов",
                input_message_content=InputTextMessageContent(
                    message_text="🍿 <b>KINOBAZA — фильмы, сериалы и шоу прямо в Telegram!</b>",
                    parse_mode="HTML",
                ),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="🍿 Открыть KINOBAZA", url=deep_link)]
                    ]
                ),
            )
        )

    try:
        await inline_query.answer(results, cache_time=60, is_personal=False)
    except TelegramBadRequest:
        try:
            await inline_query.answer(fallback_articles or results, cache_time=60, is_personal=False)
        except TelegramBadRequest as exc:
            logging.error("Ошибка inline_query.answer: %s", exc)


# ===================== ВЫДАЧА КОНТЕНТА =====================

async def send_series_entry(bot: Bot, chat_id: int, user_id: int, code: str) -> None:
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await send_service_text(bot, chat_id, "Запись не найдена в базе.")
        return

    voices = list(item.get("voices", {}).keys())
    if not voices:
        await send_service_text(bot, chat_id, "Здесь пока нет добавленных видео.")
        return

    poster = item.get("poster")
    username = await get_bot_username(bot)

    async def _send(text: str, markup: InlineKeyboardMarkup) -> Message:
        if poster:
            return await send_service_photo(bot, chat_id, poster, text, reply_markup=markup)
        return await send_service_text(bot, chat_id, text, reply_markup=markup)

    if len(voices) > 1:
        text, markup = cat.build_voices_view(user_id, code, item, bot_username=username)
        await _send(text, markup)
        return

    seasons = cat.sorted_season_keys(item["voices"][voices[0]])
    if len(seasons) > 1:
        text, markup = cat.build_seasons_view(user_id, code, item, 0, bot_username=username)
        await _send(text, markup)
        return

    text, markup = cat.build_episodes_view(
        user_id, code, item, 0, 0, 0, format_timer_text(), bot_username=username
    )
    sent = await _send(text, markup)
    active_menus[chat_id] = (sent.message_id, code, 0, 0)


async def send_movie_video(
    bot: Bot,
    chat_id: int,
    user_id: int,
    msg_id: int,
    stat_code: str,
    title: str | None = None,
    poster: str | None = None,
    item: dict | None = None,
) -> bool:
    if item is not None:
        username = await get_bot_username(bot)
        card_kb = cat.build_movie_card_markup(user_id, stat_code, item, bot_username=username)
    else:
        card_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
        )
    try:
        header = f"🎬 <b>{html.escape(title)}</b>\n" if title else ""
        caption = f"{header}Приятного просмотра! Видео автоматически удалится через {format_timer_text()}."

        if poster:
            await send_service_photo(bot, chat_id, poster, caption, reply_markup=card_kb)

        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=msg_id,
            protect_content=True,
        )
        cat.schedule_video_delete(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
        cat.log_view(user_id, stat_code, msg_id)

        if not poster:
            await send_service_text(bot, chat_id, caption, reply_markup=card_kb)

        new_achs = cat.check_view_achievements(user_id, stat_code)
        if new_achs:
            await notify_new_achievements(bot, chat_id, new_achs)
        return True
    except TelegramBadRequest:
        home_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
        )
        await send_service_text(
            bot, chat_id, "Файл не найден в базе. Возможно, он был удалён.", reply_markup=home_kb
        )
        return False


async def process_start_arg(bot: Bot, chat_id: int, user_id: int, arg: str) -> None:
    clean = arg.strip()
    low = clean.lower()

    if low == "menu":
        text, markup = cat.build_main_menu_view(user_id, channel_url_or_none())
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    # Публичный просмотр профиля другого зрителя
    if low.startswith("prof_"):
        raw_uid = low[5:]
        if raw_uid.isdigit():
            target_uid = int(raw_uid)
            if target_uid == user_id:
                username = await get_bot_username(bot)
                text, markup = cat.build_profile_view(user_id, cat.get_user_name(user_id), bot_username=username)
            else:
                text, markup = cat.build_public_profile_view(target_uid)
            await send_service_text(bot, chat_id, text, reply_markup=markup)
            return

    # Вход в комнату «Киновечер на двоих»
    if low.startswith("duo_"):
        sid = low[4:]
        status, sess = cat.join_match_session(sid, user_id)
        if status == "not_found":
            text, markup = cat.build_duo_intro_view()
            await send_service_text(
                bot, chat_id, f"Комната не найдена или устарела.\n\n{text}", reply_markup=markup
            )
            return
        if status == "full":
            text, markup = cat.build_duo_intro_view()
            await send_service_text(
                bot, chat_id, f"В этой комнате уже есть два участника. Создайте новую!\n\n{text}", reply_markup=markup
            )
            return
        if status == "joined" and sess:
            partner_name = html.escape(cat.get_user_name(user_id))
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="▶️ Перейти к выбору", callback_data=f"duo:go:{sid}")]]
            )
            await send_with_retry(
                lambda: bot.send_message(
                    chat_id=sess["creator_id"],
                    text=f"🎉 <b>{partner_name}</b> присоединился к вашему «Киновечеру на двоих»! Пора выбирать кино 🍿",
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            )
        username = await get_bot_username(bot)
        text, markup = cat.build_duo_vote_view(sid, user_id, username)
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    content_type, data = cat.parse_start_arg(clean)
    if content_type == "invalid" or not data:
        home_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
        )
        await send_service_text(
            bot, chat_id, "Некорректная ссылка. Попробуйте найти фильм, сериал или шоу через меню.", reply_markup=home_kb
        )
        return

    if content_type == "catalog_movie":
        code = data[0]
        item = cat.load_catalog().get(code)
        if not item:
            await send_service_text(bot, chat_id, "Фильм не найден в базе.")
            return
        await send_movie_video(
            bot,
            chat_id,
            user_id,
            item["msg_id"],
            code,
            cat.format_title(code, item),
            item.get("poster"),
            item=item,
        )
        return

    if content_type == "catalog_series":
        await send_series_entry(bot, chat_id, user_id, data[0])
        return

    if content_type == "movie":
        await send_movie_video(bot, chat_id, user_id, data[0], f"m_{data[0]}")
        return

    builder = InlineKeyboardBuilder()
    for index, msg_id in enumerate(data, start=1):
        builder.button(text=f"Серия {index}", callback_data=f"ep_{msg_id}")
    builder.adjust(3)
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    await send_service_text(
        bot,
        chat_id,
        f"Выберите серию (каждое видео автоматически удалится через {format_timer_text()}):",
        reply_markup=builder.as_markup(),
    )


async def send_series_episode(
    callback: CallbackQuery,
    bot: Bot,
    code: str,
    voice_idx: int,
    season_idx: int,
    ep_idx: int,
    from_next_btn: bool,
    from_continue: bool = False,
) -> None:
    if not isinstance(callback.message, Message):
        return
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id

    if not check_cooldown(user_id, VIDEO_COOLDOWN_SECONDS):
        await callback.answer("Не так быстро, подождите секунду ⏳")
        return

    if not await is_subscribed(bot, user_id):
        await callback.answer("Сначала подпишитесь на канал.", show_alert=True)
        await send_subscribe_prompt(bot, chat_id, user_id, code)
        return

    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await callback.answer("Запись не найдена.", show_alert=True)
        return

    voices = list(item.get("voices", {}).keys())
    if voice_idx >= len(voices):
        await callback.answer("Озвучка обновилась, откройте заново.", show_alert=True)
        return
    vname = voices[voice_idx]
    seasons = cat.sorted_season_keys(item["voices"][vname])
    if season_idx >= len(seasons):
        await callback.answer("Список сезонов обновился, откройте заново.", show_alert=True)
        return
    sname = seasons[season_idx]
    eps = item["voices"][vname][sname]
    if ep_idx >= len(eps):
        await callback.answer("Список обновился, откройте заново.", show_alert=True)
        return

    msg_id = eps[ep_idx]
    next_markup = cat.build_next_episode_markup(
        code, item, voice_idx, season_idx, ep_idx, include_open=from_continue
    )

    try:
        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=msg_id,
            protect_content=True,
            reply_markup=next_markup,
        )
    except TelegramBadRequest:
        await callback.answer("Видео не найдено в базе.", show_alert=True)
        return

    cat.schedule_video_delete(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
    cat.mark_watched(user_id, code, msg_id)
    cat.log_view(user_id, code, msg_id)
    unit_cap = cat.ep_word(item, "cap")
    sent_word = "отправлен" if item["type"] == "show" else "отправлена"
    await callback.answer(f"{unit_cap} {ep_idx + 1} {sent_word}! Удалится через {format_timer_text()}.")

    page = ep_idx // cat.EPISODES_PER_PAGE
    username = await get_bot_username(bot)

    if from_continue:
        # Обновляем список «Продолжить», чтобы кнопка сразу сдвинулась на следующую серию
        text, markup = cat.build_history_view(user_id)
        await edit_card_message(callback, bot, text, markup, keep_photo=False)
    elif from_next_btn:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        info = active_menus.get(chat_id)
        if info and info[1] == code and info[2] == voice_idx and info[3] == season_idx:
            updated_kb = cat.build_episodes_keyboard(
                user_id, code, item, voice_idx, season_idx, page, bot_username=username
            )
            try:
                await bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=info[0], reply_markup=updated_kb
                )
            except TelegramBadRequest:
                pass
    else:
        updated_kb = cat.build_episodes_keyboard(
            user_id, code, item, voice_idx, season_idx, page, bot_username=username
        )
        try:
            await callback.message.edit_reply_markup(reply_markup=updated_kb)
        except TelegramBadRequest:
            pass
        active_menus[chat_id] = (callback.message.message_id, code, voice_idx, season_idx)

    new_achs = cat.check_view_achievements(user_id, code)
    if new_achs:
        await notify_new_achievements(bot, chat_id, new_achs)


# ===================== АДМИН-КОМАНДЫ =====================

def is_admin(message: Message) -> bool:
    return bool(message.from_user and message.from_user.id in ADMIN_IDS)


@router.message(Command("admin", "help"))
async def admin_help(message: Message) -> None:
    if not is_admin(message):
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📊 Просмотры за сегодня (кто и что)", callback_data="adm:today:users:0")]
        ]
    )
    await message.answer(
        "<b>Команды администратора</b>\n\n"
        "• <code>/add код [s2] 10-14 [| Название | год]</code> — добавить сериал (можно в подписи к фото)\n"
        "• <code>/addsh код [s2] 10-14 [| Название | год]</code> — добавить шоу (можно в подписи к фото)\n"
        "• <code>/addv код | Озвучка | сезон | 10-14</code> — добавить серии/выпуски в озвучку\n"
        "• <code>/addm код ID | Название | год</code> — добавить фильм (можно в подписи к фото)\n"
        "• <code>/poster код</code> — задать обложку (в подписи к фото или ответом; <code>/poster код del</code> — удалить)\n"
        "• <code>/title код Название | год</code> — изменить название и год\n"
        "• <code>/fwd код [s2] [| Озвучка]</code> — пересылка видео для сериала (<code>/fwdsh</code> — для шоу, <code>/done</code> — завершить)\n"
        "• <code>/info код</code> — подробности, обложка, сезоны и все ID\n"
        "• <code>/list</code> — весь каталог\n"
        "• <code>/del_ep код [s2] номер</code> — удалить одну серию/выпуск\n"
        "• <code>/del код</code> — удалить запись целиком\n"
        "• <code>/stats</code> — общая статистика бота\n"
        "• <code>/today</code> — кто и что смотрел сегодня\n"
        "• <code>/broadcast текст</code> — рассылка (или ответом на любой пост)\n"
        "• <code>/backup</code> — скачать резервные копии базы",
        reply_markup=kb,
        parse_mode="HTML",
    )


@router.message(Command("today"))
async def admin_today_cmd(message: Message) -> None:
    if not is_admin(message):
        return
    text, markup = cat.build_admin_today_view(mode="users", page=0)
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


async def handle_add_episodic(
    message: Message, command: CommandObject, bot: Bot, item_type: str
) -> None:
    if not is_admin(message):
        return
    cmd_name = "/addsh" if item_type == "show" else "/add"
    example = (
        "/addsh ostrova 10-15 | Три острова | 2026"
        if item_type == "show"
        else "/add fallout 10-17 | Фоллаут | 2024"
    )
    if not command.args:
        await message.answer(
            f"Формат: {cmd_name} код [s2] ID_видео [| Название | год]\n"
            "Можно отправить прямо в подписи к фото-обложке!\n"
            f"Пример: {example}"
        )
        return

    pipe_parts = [p.strip() for p in command.args.split("|")]
    tokens = pipe_parts[0].split()
    if len(tokens) < 2:
        await message.answer(f"Укажите код и ID видео. Пример: {example}")
        return

    code = tokens[0].lower()
    if not cat.CODE_RE.match(code):
        await message.answer("Код должен быть 1–32 символа: латиница (a-z), цифры, _ и -.")
        return

    title = pipe_parts[1] if len(pipe_parts) >= 2 and pipe_parts[1] else None
    year: int | None = None
    if len(pipe_parts) >= 3 and pipe_parts[2]:
        if pipe_parts[2].isdigit():
            year = int(pipe_parts[2])
        else:
            await message.answer("Год должен быть числом (например: 2026).")
            return

    rest = tokens[1:]
    if re.fullmatch(r"s\d+", rest[0].lower()) and len(rest) >= 2:
        season = str(int(rest[0][1:]))
        ep_raw = " ".join(rest[1:])
    else:
        season = "1"
        ep_raw = " ".join(rest)

    new_ids = cat.parse_episode_tokens(ep_raw)
    if not new_ids:
        await message.answer("Не удалось распознать ID. Пример: 10-14 или 18 19 20")
        return

    poster = extract_poster_id(message)
    catalog_data = cat.load_catalog()
    voice = cat.default_voice_for(catalog_data.get(code))
    ok, added, total_s, err_or_voice = cat.add_episodes_to_catalog(
        code, voice, season, new_ids, title=title, year=year, poster=poster, item_type=item_type
    )
    if not ok:
        await message.answer(err_or_voice)
        return

    updated_item = cat.load_catalog()[code]
    display_title = cat.format_title(code, updated_item)
    username = await get_bot_username(bot)
    link = f"https://t.me/{username}?start={code}"
    poster_line = "🖼 Обложка: установлена\n" if updated_item.get("poster") else ""
    notify_line = ""
    if added > 0:
        subs = cat.get_series_subscribers(code)
        if subs:
            asyncio.create_task(notify_subscribers(bot, code, voice, season, added))
            notify_line = f"\n🔔 Отправляю уведомления подписчикам ({len(subs)})..."

    await message.answer(
        f"Готово! {cat.item_icon(updated_item)} {display_title} [{code}]\n"
        f"{poster_line}"
        f"Озвучка: {voice} · Сезон: {season}\n"
        f"Добавлено {cat.ep_word(updated_item, 'gen_pl')}: {added} (в сезоне: {total_s})\n"
        f"Постоянная ссылка:\n{link}{notify_line}"
    )


@router.message(Command("add"))
async def admin_add_series(message: Message, command: CommandObject, bot: Bot) -> None:
    await handle_add_episodic(message, command, bot, item_type="series")


@router.message(Command("addsh", "addshow"))
async def admin_add_show(message: Message, command: CommandObject, bot: Bot) -> None:
    await handle_add_episodic(message, command, bot, item_type="show")


@router.message(Command("addv"))
async def admin_add_voice(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    if not command.args or command.args.count("|") < 3:
        await message.answer(
            "Формат: /addv код | Озвучка | сезон | ID_серий\n"
            "Пример: /addv fallout | LostFilm | 1 | 10-17"
        )
        return

    parts = [p.strip() for p in command.args.split("|", maxsplit=3)]
    code, voice, season_raw, ep_raw = parts[0].lower(), parts[1], parts[2].lower().lstrip("s"), parts[3]

    if not cat.CODE_RE.match(code):
        await message.answer("Код: 1–32 символа (латиница, цифры, _ и -).")
        return
    if not voice or len(voice) > 32:
        await message.answer("Название озвучки должно быть от 1 до 32 символов.")
        return
    if not season_raw.isdigit():
        await message.answer("Номер сезона должен быть числом (например, 1 или 2).")
        return
    season = str(int(season_raw))
    new_ids = cat.parse_episode_tokens(ep_raw)
    if not new_ids:
        await message.answer("Не удалось распознать ID.")
        return

    poster = extract_poster_id(message)
    ok, added, total_s, err = cat.add_episodes_to_catalog(
        code, voice, season, new_ids, poster=poster, strict_type=False
    )
    if not ok:
        await message.answer(err)
        return

    username = await get_bot_username(bot)
    link = f"https://t.me/{username}?start={code}"
    notify_line = ""
    if added > 0:
        subs = cat.get_series_subscribers(code)
        if subs:
            asyncio.create_task(notify_subscribers(bot, code, voice, season, added))
            notify_line = f"\n🔔 Уведомляю подписчиков ({len(subs)})..."

    await message.answer(
        f"Готово! Код: {code}\n"
        f"Озвучка: {voice} · Сезон: {season}\n"
        f"Добавлено: {added} (в сезоне: {total_s})\n"
        f"Ссылка: {link}{notify_line}"
    )


@router.message(Command("addm"))
async def admin_add_movie(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer(
            "Формат: /addm код ID | Название | год(необяз.)\n"
            "Можно отправить прямо в подписи к фото-обложке!\n"
            "Пример: /addm matrix 15 | Матрица | 1999"
        )
        return

    parts = [p.strip() for p in command.args.split("|")]
    head = parts[0].split()
    if len(head) != 2 or not head[1].isdigit():
        await message.answer("Укажите код и числовой ID сообщения. Пример: /addm matrix 15 | Матрица | 1999")
        return

    code = head[0].lower()
    msg_id = int(head[1])
    if not cat.CODE_RE.match(code):
        await message.answer("Код: 1–32 символа (латиница, цифры, _ и -).")
        return

    title = parts[1] if len(parts) >= 2 and parts[1] else code
    year = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else None

    catalog_data = cat.load_catalog()
    existing = catalog_data.get(code)
    if existing and cat.is_episodic(existing):
        await message.answer("Этот код уже занят сериалом или шоу.")
        return

    poster = extract_poster_id(message) or (existing.get("poster") if existing else None)
    catalog_data[code] = {
        "type": "movie",
        "title": title,
        "year": year,
        "msg_id": msg_id,
        "poster": poster,
    }
    cat.save_catalog(catalog_data)

    username = await get_bot_username(bot)
    link = f"https://t.me/{username}?start={code}"
    poster_line = "🖼 Обложка: установлена\n" if poster else ""
    await message.answer(
        f"Фильм сохранён!\n"
        f"🎬 {cat.format_title(code, catalog_data[code])} (ID: {msg_id})\n"
        f"{poster_line}"
        f"Ссылка: {link}"
    )


@router.message(Command("poster"))
async def admin_set_poster(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer(
            "Как задать обложку:\n"
            "• Отправьте фото с подписью: /poster код\n"
            "• Или ответьте /poster код на любое фото\n"
            "• Удалить обложку: /poster код del"
        )
        return

    parts = command.args.strip().split()
    code = parts[0].lower()
    catalog_data = cat.load_catalog()
    if code not in catalog_data:
        await message.answer(f"Запись «{code}» не найдена.")
        return

    if len(parts) >= 2 and parts[1].lower() in ("del", "remove", "off", "нет"):
        catalog_data[code]["poster"] = None
        cat.save_catalog(catalog_data)
        await message.answer(f"Обложка для «{code}» удалена.")
        return

    poster = extract_poster_id(message)
    if not poster:
        await message.answer("Прикрепите фото к команде /poster код или ответьте ей на сообщение с фото.")
        return

    catalog_data[code]["poster"] = poster
    cat.save_catalog(catalog_data)
    await message.answer(f"Обложка обновлена для {cat.format_title(code, catalog_data[code])} [{code}] ✅")


@router.message(Command("title"))
async def admin_set_title(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: /title код Название | год(необяз.)\nПример: /title ostrova Три острова | 2026")
        return

    parts = command.args.strip().split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Укажите код и название.")
        return

    code = parts[0].lower()
    meta = [p.strip() for p in parts[1].split("|")]
    title = meta[0]
    year = int(meta[1]) if len(meta) >= 2 and meta[1].isdigit() else None

    catalog_data = cat.load_catalog()
    if code not in catalog_data:
        await message.answer(f"Запись «{code}» не найдена.")
        return

    catalog_data[code]["title"] = title
    if year is not None:
        catalog_data[code]["year"] = year
    elif len(meta) >= 2 and meta[1] == "":
        catalog_data[code]["year"] = None
    cat.save_catalog(catalog_data)
    await message.answer(f"Обновлено: {cat.format_title(code, catalog_data[code])} [{code}]")


@router.message(Command("fwd", "fwdsh"))
async def admin_start_fwd(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    is_show_cmd = (command.command or "").lower() == "fwdsh"
    if not command.args:
        cmd_ex = "/fwdsh ostrova" if is_show_cmd else "/fwd serial1 s2 | LostFilm"
        await message.answer(f"Формат: /{command.command} код [s2] [| Озвучка]\nПример: {cmd_ex}")
        return

    raw = command.args.strip()
    if "|" in raw:
        left, voice_part = raw.split("|", maxsplit=1)
        voice_override = voice_part.strip() or None
    else:
        left, voice_override = raw, None

    tokens = left.strip().split()
    code = tokens[0].lower()
    if not cat.CODE_RE.match(code):
        await message.answer("Код: 1–32 символа (латиница, цифры, _ и -).")
        return

    season = "1"
    if len(tokens) >= 2 and re.fullmatch(r"s\d+", tokens[1].lower()):
        season = str(int(tokens[1][1:]))

    existing = cat.load_catalog().get(code)
    if existing and existing["type"] == "movie":
        await message.answer("Этот код уже занят фильмом.")
        return

    item_type = existing["type"] if existing else ("show" if is_show_cmd else "series")
    voice = voice_override or cat.default_voice_for(existing)
    ADMIN_FORWARD_STATE[message.from_user.id] = {
        "code": code,
        "voice": voice,
        "season": season,
        "item_type": item_type,
        "added_ids": [],
    }

    kind_ru = "шоу" if item_type == "show" else "сериала"
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Готово (завершить)", callback_data="fwd_done")
    await message.answer(
        f"Режим пересылки включён для {kind_ru} <b>{html.escape(code)}</b>\n"
        f"Озвучка: {html.escape(voice)} · Сезон: {html.escape(season)}\n\n"
        "Пересылайте сюда сообщения с видео прямо из канала-базы. Когда закончите — нажмите кнопку ниже или /done.",
        reply_markup=builder.as_markup(),
        parse_mode="HTML",
    )


async def finish_forward_mode(bot: Bot, chat_id: int, admin_id: int) -> None:
    state = ADMIN_FORWARD_STATE.pop(admin_id, None)
    if not state:
        await bot.send_message(chat_id=chat_id, text="Режим пересылки сейчас не активен.")
        return

    code = state["code"]
    added_count = len(state["added_ids"])
    username = await get_bot_username(bot)
    link = f"https://t.me/{username}?start={code}"
    text = (
        f"Режим пересылки завершён.\n"
        f"Код: {code} ({state['voice']}, Сезон {state['season']})\n"
        f"Добавлено видео: {added_count}\n"
        f"Ссылка: {link}"
    )

    subs = cat.get_series_subscribers(code) if added_count > 0 else []
    if subs:
        PENDING_NOTIFY[admin_id] = {
            "code": code,
            "voice": state["voice"],
            "season": state["season"],
            "count": added_count,
        }
        builder = InlineKeyboardBuilder()
        builder.button(text=f"🔔 Уведомить подписчиков ({len(subs)})", callback_data=f"ntf_go:{code}")
        builder.button(text="Без уведомления", callback_data="ntf_skip")
        builder.adjust(1)
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=builder.as_markup())
    else:
        await bot.send_message(chat_id=chat_id, text=text)


@router.message(Command("done"))
async def admin_done_cmd(message: Message, bot: Bot) -> None:
    if not is_admin(message):
        return
    await finish_forward_mode(bot, message.chat.id, message.from_user.id)


@router.message(Command("info"))
async def admin_info(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: /info код")
        return

    code = command.args.strip().lower()
    item = cat.load_catalog().get(code)
    if not item:
        await message.answer(f"Запись «{code}» не найдена.")
        return

    username = await get_bot_username(bot)
    link = f"https://t.me/{username}?start={code}"
    poster_status = "есть ✅" if item.get("poster") else "нет"
    likes, dislikes = cat.get_rating_counts(code)
    rev_cnt = cat.count_approved_reviews(code)

    if item["type"] == "movie":
        await message.answer(
            f"🎬 {cat.format_title(code, item)} [код: {code}]\n"
            f"Обложка: {poster_status} | Оценки: 👍 {likes} / 👎 {dislikes} | Отзывы: {rev_cnt}\n"
            f"ID сообщения в базе: {item['msg_id']}\n"
            f"Ссылка: {link}"
        )
        return

    subs_cnt = len(cat.get_series_subscribers(code))
    short = cat.ep_word(item, "short")
    lines = [
        f"{cat.item_icon(item)} {cat.format_title(code, item)} [код: {code}]",
        f"Обложка: {poster_status} | Оценки: 👍 {likes} / 👎 {dislikes} | Отзывы: {rev_cnt}",
        f"Ссылка: {link}",
        f"Подписчиков на обновления: {subs_cnt}",
    ]
    for vname, seasons in item.get("voices", {}).items():
        lines.append(f"\n🎙 Озвучка: {vname}")
        for sname in cat.sorted_season_keys(seasons):
            eps = seasons[sname]
            pairs = ", ".join(f"{i}→{mid}" for i, mid in enumerate(eps, start=1))
            lines.append(f"  • Сезон {sname} ({len(eps)} {short}): {pairs}")
    await send_long_message(message, lines)


@router.message(Command("list"))
async def admin_list_series(message: Message, bot: Bot) -> None:
    if not is_admin(message):
        return
    catalog_data = cat.load_catalog()
    if not catalog_data:
        await message.answer("База пока пуста. Добавьте сериал (/add), шоу (/addsh) или фильм (/addm).")
        return

    username = await get_bot_username(bot)
    lines = ["Каталог бота:"]
    for code, item in catalog_data.items():
        title = cat.format_title(code, item)
        link = f"https://t.me/{username}?start={code}"
        p_icon = " 🖼" if item.get("poster") else ""
        icon = cat.item_icon(item)
        if item["type"] == "movie":
            lines.append(f"{icon} {title}{p_icon} [{code}] (ID {item['msg_id']}) — {link}")
        else:
            cnt = cat.count_series_episodes(item)
            short = cat.ep_word(item, "short")
            v_cnt = len(item.get("voices", {}))
            v_info = f", озв.: {v_cnt}" if v_cnt > 1 else ""
            lines.append(f"{icon} {title}{p_icon} [{code}] ({cnt} {short}{v_info}) — {link}")
    await send_long_message(message, lines)


@router.message(Command("del_ep"))
async def admin_del_episode(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer(
            "Формат: /del_ep код [s2] номер\n"
            "Или с озвучкой: /del_ep код | Озвучка | сезон | номер"
        )
        return

    raw = command.args.strip()
    catalog_data = cat.load_catalog()

    if "|" in raw:
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) != 4 or not parts[3].isdigit():
            await message.answer("Формат: /del_ep код | Озвучка | сезон | номер")
            return
        code, voice, season, ep_num = parts[0].lower(), parts[1], parts[2].lower().lstrip("s"), int(parts[3])
    else:
        tokens = raw.split()
        if len(tokens) == 2 and tokens[1].isdigit():
            code, season, ep_num = tokens[0].lower(), "1", int(tokens[1])
        elif len(tokens) == 3 and re.fullmatch(r"s\d+", tokens[1].lower()) and tokens[2].isdigit():
            code, season, ep_num = tokens[0].lower(), str(int(tokens[1][1:])), int(tokens[2])
        else:
            await message.answer("Пример: /del_ep serial1 5 или /del_ep ostrova s2 3")
            return
        voice = cat.default_voice_for(catalog_data.get(code))

    item = catalog_data.get(code)
    if not cat.is_episodic(item):
        await message.answer(f"Сериал или шоу «{code}» не найдены.")
        return

    seasons = item.get("voices", {}).get(voice)
    if not seasons or season not in seasons:
        await message.answer(f"Не найдены озвучка «{voice}» или сезон «{season}».")
        return

    eps = seasons[season]
    if ep_num < 1 or ep_num > len(eps):
        await message.answer(f"В сезоне {season} всего {len(eps)}. Укажите номер от 1 до {len(eps)}.")
        return

    removed_id = eps.pop(ep_num - 1)
    if not eps:
        del seasons[season]
    if not seasons:
        del item["voices"][voice]

    cat.save_catalog(catalog_data)
    await message.answer(f"Удалён элемент #{ep_num} (ID {removed_id}) из {code} ({voice}, Сезон {season}).")


@router.message(Command("del"))
async def admin_del_item(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: /del код")
        return

    code = command.args.strip().lower()
    catalog_data = cat.load_catalog()
    if code not in catalog_data:
        await message.answer(f"Запись «{code}» не найдена.")
        return

    del catalog_data[code]
    cat.save_catalog(catalog_data)
    cat.remove_series_subscriptions(code)
    await message.answer(f"Запись «{code}» удалена из базы.")


@router.message(Command("stats"))
async def admin_stats(message: Message) -> None:
    if not is_admin(message):
        return
    conn = cat.get_db()
    now = time.time()
    today_ts = cat.get_today_start_ts()

    total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    active_users = conn.execute("SELECT COUNT(*) FROM users WHERE is_blocked = 0").fetchone()[0]
    blocked_users = total_users - active_users
    viewers_today = conn.execute(
        "SELECT COUNT(DISTINCT user_id) FROM views WHERE viewed_at >= ?", (today_ts,)
    ).fetchone()[0]
    views_today = conn.execute("SELECT COUNT(*) FROM views WHERE viewed_at >= ?", (today_ts,)).fetchone()[0]
    views_24h = conn.execute("SELECT COUNT(*) FROM views WHERE viewed_at >= ?", (now - 86400,)).fetchone()[0]
    views_7d = conn.execute("SELECT COUNT(*) FROM views WHERE viewed_at >= ?", (now - 7 * 86400,)).fetchone()[0]
    views_all = conn.execute("SELECT COUNT(*) FROM views").fetchone()[0]
    pending_dels = conn.execute("SELECT COUNT(*) FROM delete_queue").fetchone()[0]
    total_subs = conn.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0]
    total_favs = conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
    total_votes = conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0]
    total_revs = conn.execute("SELECT COUNT(*) FROM reviews WHERE status = 'approved'").fetchone()[0]
    total_achs = conn.execute("SELECT COUNT(*) FROM achievements").fetchone()[0]
    top_rows = conn.execute(
        "SELECT code, COUNT(*) AS cnt FROM views GROUP BY code ORDER BY cnt DESC LIMIT 10"
    ).fetchall()

    catalog_data = cat.load_catalog()
    lines = [
        "📊 Статистика бота:",
        f"• Пользователей всего: {total_users} (активных: {active_users}, заблокировали: {blocked_users})",
        f"• Сегодня смотрели: {viewers_today} чел. ({views_today} просм.)",
        f"• Просмотров: {views_24h} за 24 ч. | {views_7d} за 7 дн. | {views_all} всего",
        f"• Подписок: {total_subs} | Избранное: {total_favs} | Оценок: {total_votes}",
        f"• Отзывов: {total_revs} | Выдано ачивок: {total_achs}",
        f"• Видео ждут автоудаления: {pending_dels}",
        f"• Записей в каталоге: {len(catalog_data)}",
    ]
    if top_rows:
        lines.append("\n🔥 Топ-10 популярных:")
        for i, (code, cnt) in enumerate(top_rows, start=1):
            label = cat.format_title(code, catalog_data[code]) if code in catalog_data else code
            lines.append(f"{i}. {label} — {cnt} просм.")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👀 Кто и что смотрел сегодня", callback_data="adm:today:users:0")]
        ]
    )
    await message.answer("\n".join(lines), reply_markup=kb)


@router.message(Command("broadcast"))
async def admin_broadcast(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if BROADCAST_RUNNING:
        await message.answer("Предыдущая рассылка ещё идёт. Дождитесь завершения.")
        return

    user_count = len(cat.get_active_user_ids())
    if user_count == 0:
        await message.answer("В базе пока нет активных пользователей для рассылки.")
        return

    if message.reply_to_message:
        PENDING_BROADCAST[message.from_user.id] = {
            "mode": "copy",
            "text": None,
            "chat_id": message.reply_to_message.chat.id,
            "msg_id": message.reply_to_message.message_id,
        }
        preview = "Будет скопировано сообщение, на которое вы ответили."
    elif command.args:
        PENDING_BROADCAST[message.from_user.id] = {
            "mode": "text",
            "text": command.args.strip(),
            "chat_id": None,
            "msg_id": None,
        }
        preview = f"Текст рассылки:\n{command.args.strip()[:500]}"
    else:
        await message.answer(
            "Как запустить рассылку:\n"
            "• /broadcast Текст объявления\n"
            "• Или ответьте командой /broadcast на любой готовый пост."
        )
        return

    builder = InlineKeyboardBuilder()
    builder.button(text=f"🚀 Отправить ({user_count})", callback_data="bc_go")
    builder.button(text="❌ Отмена", callback_data="bc_cancel")
    builder.adjust(2)
    await message.answer(
        f"Подтвердите рассылку на {user_count} пользователей:\n\n{preview}",
        reply_markup=builder.as_markup(),
    )


@router.message(Command("backup"))
async def admin_backup(message: Message) -> None:
    if not is_admin(message):
        return
    sent_any = False

    if cat.DB_PATH.exists():
        await message.answer_document(
            FSInputFile(cat.DB_PATH, filename="series.json"),
            caption="Резервная копия каталога (series.json)",
        )
        sent_any = True

    if cat.SQLITE_PATH.exists():
        tmp_db = cat.DATA_DIR / "bot_state_backup.db"
        try:
            src = cat.get_db()
            src.commit()
            dst = sqlite3.connect(tmp_db)
            src.backup(dst)
            dst.close()
            await message.answer_document(
                FSInputFile(tmp_db, filename="bot_state.db"),
                caption="Резервная копия базы данных (bot_state.db)",
            )
            sent_any = True
        finally:
            if tmp_db.exists():
                tmp_db.unlink(missing_ok=True)

    if not sent_any:
        await message.answer("Файлы базы пока не созданы.")


# ===================== ПЕРЕСЫЛКА ДЛЯ АДМИНА =====================

@router.message(
    F.from_user.id.in_(ADMIN_IDS),
    lambda m: m.from_user is not None and m.from_user.id in ADMIN_FORWARD_STATE,
)
async def admin_forward_receiver(message: Message) -> None:
    admin_id = message.from_user.id
    state = ADMIN_FORWARD_STATE[admin_id]
    fwd = extract_forwarded_channel_msg(message)
    if not fwd:
        await message.answer("Перешлите именно сообщение из канала-базы. Чтобы закончить — /done.")
        return

    fwd_chat_id, fwd_msg_id = fwd
    if fwd_chat_id != STORAGE_CHANNEL_ID:
        await message.answer(
            f"Сообщение не из канала-базы! ID: {fwd_chat_id}, ожидается: {STORAGE_CHANNEL_ID}"
        )
        return

    ok, added, total_s, err = cat.add_episodes_to_catalog(
        state["code"],
        state["voice"],
        state["season"],
        [fwd_msg_id],
        item_type=state.get("item_type", "series"),
        strict_type=False,
    )
    if not ok:
        await message.answer(err)
        return

    if added > 0:
        state["added_ids"].append(fwd_msg_id)
        label = "Выпуск" if state.get("item_type") == "show" else "Серия"
        await message.answer(
            f"➕ Добавлено: {label} #{total_s} (ID {fwd_msg_id}) → {state['code']} "
            f"[{state['voice']}, Сезон {state['season']}]"
        )
    else:
        await message.answer(f"ℹ️ ID {fwd_msg_id} уже есть в этом сезоне, пропущено.")


# ===================== ОПЛАТА ДОНАТОВ (STARS И СБП) =====================

@router.pre_checkout_query()
async def process_pre_checkout(pre_checkout_query: PreCheckoutQuery) -> None:
    await pre_checkout_query.answer(ok=True)


@router.message(F.successful_payment)
async def process_successful_payment(message: Message, bot: Bot) -> None:
    payment = message.successful_payment
    if not payment or not message.from_user:
        return
    cat.upsert_user(message.from_user)
    user = message.from_user
    amount = payment.total_amount

    got_ach = cat.unlock_achievement(user.id, "patron")
    ach_note = "\n\n🏅 Вы получили ачивку <b>«☕ Меценат»</b> в профиль!" if got_ach else ""

    home_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
    )
    await message.answer(
        f"❤️ <b>Огромное спасибо за поддержку ({amount} ⭐)!</b>\n\n"
        f"Благодаря вам кинотеатр остаётся бесплатным и регулярно пополняется новинками 🍿{ach_note}",
        reply_markup=home_kb,
        parse_mode="HTML",
    )

    name = html.escape(user.full_name or "Зритель")
    uname = f" (@{html.escape(user.username)})" if user.username else ""
    admin_text = (
        f"⭐ <b>Новый донат в боте!</b>\n\n"
        f"👤 От: <a href=\"tg://user?id={user.id}\">{name}</a>{uname} [<code>{user.id}</code>]\n"
        f"💰 Сумма: <b>{amount} Stars</b>"
    )
    for admin_id in ADMIN_IDS:
        await send_with_retry(
            lambda aid=admin_id: bot.send_message(chat_id=aid, text=admin_text, parse_mode="HTML")
        )


async def send_sbp_notice_to_admins(
    bot: Bot, user, chat_id: int, comment: str = "Без комментария"
) -> None:
    user_id = user.id
    home_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
    )
    now = time.monotonic()
    wait = int(SBP_COOLDOWN_SECONDS - (now - last_sbp_ts.get(user_id, 0.0)))
    if wait > 0:
        await send_service_text(
            bot,
            chat_id,
            f"⏳ Вы недавно уже отправляли уведомление. Попробуйте ещё раз через {wait} сек.",
            reply_markup=home_kb,
        )
        return

    last_sbp_ts[user_id] = now
    name = html.escape(user.full_name or "Зритель")
    uname = f" (@{html.escape(user.username)})" if user.username else ""

    admin_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❤️ Поблагодарить (+ ачивка Меценат)", callback_data=f"sbp_ok:{user_id}")],
            [InlineKeyboardButton(text="🗑 Закрыть", callback_data="sbp_hide")],
        ]
    )
    admin_text = (
        f"💸 <b>Уведомление о переводе по СБП!</b>\n\n"
        f"👤 От: <a href=\"tg://user?id={user_id}\">{name}</a>{uname} [<code>{user_id}</code>]\n"
        f"💬 Комментарий: <b>{html.escape(comment[:300])}</b>"
    )
    for admin_id in ADMIN_IDS:
        await send_with_retry(
            lambda aid=admin_id: bot.send_message(
                chat_id=aid, text=admin_text, reply_markup=admin_kb, parse_mode="HTML"
            )
        )

    await send_service_text(
        bot,
        chat_id,
        "❤️ <b>Спасибо! Уведомление отправлено администратору.</b>\n\n"
        "После подтверждения вы получите ачивку «☕ Меценат» в профиль 🍿",
        reply_markup=home_kb,
    )


# ===================== CALLBACK-ОБРАБОТЧИКИ МЕНЮ =====================

@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data == "m:home")
async def cb_menu_home(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_main_menu_view(callback.from_user.id, channel_url_or_none())
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:prof")
async def cb_menu_profile(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    username = await get_bot_username(bot)
    text, markup = cat.build_profile_view(
        callback.from_user.id, callback.from_user.full_name, bot_username=username
    )
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:leaders")
async def cb_menu_leaders(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_top_viewers_view(callback.from_user.id)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:duo")
async def cb_menu_duo(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_duo_intro_view()
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "duo:new")
async def cb_duo_new(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, 1.0):
        await callback.answer("Подождите секунду ⏳")
        return
    if not cat.load_catalog():
        await callback.answer("Каталог пока пуст.", show_alert=True)
        return
    sid = cat.create_match_session(callback.from_user.id)
    username = await get_bot_username(bot)
    text, markup = cat.build_duo_room_created_view(sid, username)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer("Комната создана!")


@router.callback_query(F.data.startswith("duo:go:"))
async def cb_duo_go(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    sid = (callback.data or "").split(":", maxsplit=2)[2]
    username = await get_bot_username(bot)
    text, markup = cat.build_duo_vote_view(sid, callback.from_user.id, username)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data.startswith("duo:v:"))
async def cb_duo_vote(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    cat.upsert_user(callback.from_user)
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return

    parts = callback.data.split(":")
    if len(parts) != 5 or parts[4] not in ("1", "-1"):
        await callback.answer()
        return
    sid, code, vote = parts[2], parts[3], int(parts[4])

    is_match = cat.record_match_vote(sid, user_id, code, vote)
    if is_match:
        item = cat.load_catalog().get(code)
        sess = cat.get_match_session(sid)
        if item and sess and sess["partner_id"]:
            title = html.escape(cat.format_title(code, item))
            icon = cat.item_icon(item)
            match_text = (
                f"🎉 <b>Совпадение в «Киновечере на двоих»!</b>\n\n"
                f"Вы оба выбрали: {icon} <b>{title}</b>\n"
                f"Приятного просмотра! 🍿"
            )
            match_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="▶️ Смотреть сейчас", callback_data=f"open:{code}")],
                    [InlineKeyboardButton(text="🎲 Искать ещё совпадение", callback_data=f"duo:go:{sid}")],
                    [InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")],
                ]
            )
            await edit_card_message(callback, bot, match_text, match_kb, keep_photo=False)
            await callback.answer("🎉 Совпадение!")

            other_id = sess["partner_id"] if user_id == sess["creator_id"] else sess["creator_id"]
            await send_with_retry(
                lambda: bot.send_message(
                    chat_id=other_id, text=match_text, reply_markup=match_kb, parse_mode="HTML"
                )
            )
            return

    username = await get_bot_username(bot)
    text, markup = cat.build_duo_vote_view(sid, user_id, username)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer("👍 Записано!" if vote == 1 else "Пропущено")


@router.callback_query(F.data == "m:fav")
async def cb_menu_favorites(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_favorites_view(callback.from_user.id)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:choice")
async def cb_menu_choice(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_choice_view()
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:donate")
async def cb_menu_donate(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_donate_view(DONATE_STARS_AMOUNTS, DONATE_DETAILS)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data.startswith("don_star:"))
async def cb_donate_stars(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    cat.upsert_user(callback.from_user)
    if not check_cooldown(user_id, 1.0):
        await callback.answer("Подождите секунду ⏳")
        return

    raw_amt = callback.data.split(":", maxsplit=1)[1]
    if not raw_amt.isdigit() or int(raw_amt) <= 0:
        await callback.answer("Некорректная сумма.", show_alert=True)
        return
    amount = int(raw_amt)

    await callback.answer()
    try:
        inv = await bot.send_invoice(
            chat_id=callback.message.chat.id,
            title="Поддержка KINOBAZA ☕",
            description="Добровольная поддержка на хостинг и развитие бота",
            payload=f"donate:{user_id}:{amount}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Поддержка проекта", amount=amount)],
        )
        cat.track_service_message(callback.message.chat.id, inv.message_id)
    except TelegramBadRequest as exc:
        logging.error("Ошибка создания счёта Stars: %s", exc)
        await callback.message.answer("Не удалось создать счёт. Попробуйте позже.")


@router.callback_query(F.data == "don_sbp")
async def cb_donate_sbp(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    user_id = callback.from_user.id
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    reset_user_modes(user_id)
    USER_SBP_MODE.add(user_id)
    text, markup = cat.build_sbp_confirm_view()
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "don_sbp_send")
async def cb_donate_sbp_send(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message):
        return
    user = callback.from_user
    cat.upsert_user(user)
    USER_SBP_MODE.discard(user.id)
    await callback.answer("Отправлено!")
    await clear_old_messages(bot, callback.message.chat.id)
    await send_sbp_notice_to_admins(bot, user, callback.message.chat.id)


@router.callback_query(F.data.startswith("sbp_ok:"))
async def cb_sbp_ok(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    raw_uid = (callback.data or "").split(":", maxsplit=1)[1]
    if not raw_uid.isdigit():
        await callback.answer()
        return
    target_uid = int(raw_uid)

    got_ach = cat.unlock_achievement(target_uid, "patron")
    ach_note = "\n\n🏅 Вы получили ачивку <b>«☕ Меценат»</b> в профиль!" if got_ach else ""

    home_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
    )
    delivered, is_blk = await send_with_retry(
        lambda: bot.send_message(
            chat_id=target_uid,
            text=(
                "❤️ <b>Перевод получен — огромное спасибо за поддержку!</b>\n\n"
                f"Благодаря вам бот остаётся бесплатным и продолжает пополняться новинками 🍿{ach_note}"
            ),
            reply_markup=home_kb,
            parse_mode="HTML",
        )
    )
    if is_blk:
        cat.mark_user_blocked(target_uid)

    note = "✅ Подтверждено (благодарность и ачивка отправлены)" if delivered else "✅ Подтверждено (зритель заблокировал бота)"
    base_text = callback.message.html_text or callback.message.text or ""
    try:
        await callback.message.edit_text(f"{base_text}\n\n<b>{note}</b>", parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer("Готово!")


@router.callback_query(F.data == "sbp_hide")
async def cb_sbp_hide(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    base_text = callback.message.html_text or callback.message.text or ""
    try:
        await callback.message.edit_text(f"{base_text}\n\n<i>🗑 Закрыто</i>", parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer("Закрыто.")


@router.callback_query(F.data == "m:req")
async def cb_menu_request(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    user_id = callback.from_user.id
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    reset_user_modes(user_id)
    USER_REQUEST_MODE.add(user_id)
    text, markup = cat.build_request_prompt_view()
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:search")
async def cb_menu_search(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_search_help_view()
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data.startswith("m:cat:"))
async def cb_menu_catalog(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 4 or not parts[3].isdigit():
        await callback.answer()
        return
    text, markup = cat.build_catalog_page_view(parts[2], int(parts[3]))
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:top")
async def cb_menu_top(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_popular_view()
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:hist")
async def cb_menu_hist(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_history_view(callback.from_user.id)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:subs")
async def cb_menu_subs(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_my_subs_view(callback.from_user.id)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data.startswith("m:rnd:"))
async def cb_menu_random(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    exclude_code = (callback.data or "").split(":", maxsplit=2)[2]
    text, markup = cat.build_random_view(exclude_code)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


# ===================== CALLBACK-ОБРАБОТЧИКИ ОТЗЫВОВ, ИЗБРАННОГО И ОЦЕНОК =====================

@router.callback_query(F.data.startswith("rev:list:"))
async def cb_reviews_list(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 4 or not parts[3].isdigit():
        await callback.answer()
        return
    code, page = parts[2], int(parts[3])
    item = cat.load_catalog().get(code)
    if not item:
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    text, markup = cat.build_reviews_view(code, item, page)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data.startswith("rev:add:"))
async def cb_review_add(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    user_id = callback.from_user.id
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    code = (callback.data or "").split(":", maxsplit=2)[2]
    item = cat.load_catalog().get(code)
    if not item:
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    reset_user_modes(user_id)
    USER_REVIEW_MODE[user_id] = code
    text, markup = cat.build_review_prompt_view(code, item)
    await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data.startswith("rev_ok:"))
async def cb_review_approve(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    raw_id = (callback.data or "").split(":", maxsplit=1)[1]
    if not raw_id.isdigit():
        await callback.answer()
        return
    rev = cat.get_review_by_id(int(raw_id))
    if not rev:
        await callback.answer("Отзыв не найден.", show_alert=True)
        return
    rid, target_uid, code, _, status = rev
    if status != "pending":
        await callback.answer("Уже обработан.")
        return

    cat.set_review_status(rid, "approved")
    item = cat.load_catalog().get(code)
    title = html.escape(cat.format_title(code, item)) if item else html.escape(code)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="💬 Открыть отзывы", callback_data=f"rev:list:{code}:0")]]
    )
    await send_with_retry(
        lambda: bot.send_message(
            chat_id=target_uid,
            text=f"✅ <b>Ваш отзыв на «{title}» опубликован!</b> Спасибо за мнение 💬",
            reply_markup=kb,
            parse_mode="HTML",
        )
    )

    base_text = callback.message.html_text or callback.message.text or ""
    try:
        await callback.message.edit_text(f"{base_text}\n\n<b>✅ Одобрено и опубликовано</b>", parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer("Одобрено!")


@router.callback_query(F.data.startswith("rev_no:"))
async def cb_review_reject(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    raw_id = (callback.data or "").split(":", maxsplit=1)[1]
    if not raw_id.isdigit():
        await callback.answer()
        return
    cat.set_review_status(int(raw_id), "rejected")
    base_text = callback.message.html_text or callback.message.text or ""
    try:
        await callback.message.edit_text(f"{base_text}\n\n<i>❌ Отклонено</i>", parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer("Отклонено.")


@router.callback_query(F.data.startswith("fav:"))
async def cb_toggle_fav(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    cat.upsert_user(callback.from_user)
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return

    code = callback.data.split(":", maxsplit=1)[1]
    if code not in cat.load_catalog():
        await callback.answer("Запись не найдена.", show_alert=True)
        return

    now_fav = cat.toggle_favorite(user_id, code)
    if callback.message.reply_markup:
        new_rows = []
        for row in callback.message.reply_markup.inline_keyboard:
            new_row = []
            for btn in row:
                if btn.callback_data == f"fav:{code}":
                    new_row.append(
                        btn.model_copy(update={"text": "💔 Из избранного" if now_fav else "❤️ В избранное"})
                    )
                else:
                    new_row.append(btn)
            new_rows.append(new_row)
        try:
            await callback.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup(inline_keyboard=new_rows)
            )
        except TelegramBadRequest:
            pass
    await callback.answer("Добавлено в избранное ❤️" if now_fav else "Убрано из избранного.")


@router.callback_query(F.data.startswith("rate:"))
async def cb_rate_item(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    cat.upsert_user(callback.from_user)
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return

    parts = callback.data.split(":")
    if len(parts) != 3 or parts[2] not in ("1", "-1"):
        await callback.answer()
        return
    code, vote = parts[1], int(parts[2])
    if code not in cat.load_catalog():
        await callback.answer("Запись не найдена.", show_alert=True)
        return

    new_vote = cat.toggle_vote(user_id, code, vote)
    likes, dislikes, _ = cat.get_rating_info(user_id, code)

    if callback.message.reply_markup:
        new_rows = []
        for row in callback.message.reply_markup.inline_keyboard:
            new_row = []
            for btn in row:
                if btn.callback_data == f"rate:{code}:1":
                    new_row.append(btn.model_copy(update={"text": f"👍 {likes}" + (" •" if new_vote == 1 else "")}))
                elif btn.callback_data == f"rate:{code}:-1":
                    new_row.append(btn.model_copy(update={"text": f"👎 {dislikes}" + (" •" if new_vote == -1 else "")}))
                else:
                    new_row.append(btn)
            new_rows.append(new_row)
        try:
            await callback.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup(inline_keyboard=new_rows)
            )
        except TelegramBadRequest:
            pass

    msg = "Спасибо за оценку! 👍" if new_vote == 1 else ("Оценка учтена 👎" if new_vote == -1 else "Оценка снята")
    await callback.answer(msg)


# ===================== CALLBACK-ОБРАБОТЧИКИ АДМИНКИ И ЗАЯВОК =====================

@router.callback_query(F.data.startswith("adm:today:"))
async def cb_admin_today(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 4 or not parts[3].isdigit():
        await callback.answer()
        return
    mode = parts[2] if parts[2] in ("users", "log") else "users"
    page = int(parts[3])
    text, markup = cat.build_admin_today_view(mode=mode, page=page)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("req_done:"))
async def cb_req_done(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    raw_uid = (callback.data or "").split(":", maxsplit=1)[1]
    if not raw_uid.isdigit():
        await callback.answer()
        return
    target_uid = int(raw_uid)

    home_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
    )
    delivered, is_blk = await send_with_retry(
        lambda: bot.send_message(
            chat_id=target_uid,
            text=(
                "🎉 <b>Ваша заявка выполнена!</b>\n\n"
                "Запрошенный фильм, сериал или шоу уже добавлено в базу — найдите его через поиск или в разделе «🆕 Новинки» 🔎"
            ),
            reply_markup=home_kb,
            parse_mode="HTML",
        )
    )
    if is_blk:
        cat.mark_user_blocked(target_uid)

    status_note = "✅ Выполнено (зритель уведомлён)" if delivered else "✅ Выполнено (зритель заблокировал бота)"
    base_text = callback.message.html_text or callback.message.text or ""
    try:
        await callback.message.edit_text(f"{base_text}\n\n<b>{status_note}</b>", parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer("Отмечено как выполненное!")


@router.callback_query(F.data == "req_hide")
async def cb_req_hide(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    base_text = callback.message.html_text or callback.message.text or ""
    try:
        await callback.message.edit_text(f"{base_text}\n\n<i>🗑 Закрыто без уведомления</i>", parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer("Закрыто.")


# ===================== CALLBACK-ОБРАБОТЧИКИ КОНТЕНТА =====================

@router.callback_query(F.data == "chk_sub")
async def cb_check_sub(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message):
        return
    user_id = callback.from_user.id
    cat.upsert_user(callback.from_user)
    if not check_cooldown(user_id, 0.8):
        await callback.answer("Подождите секунду ⏳")
        return

    if not await is_subscribed(bot, user_id):
        await callback.answer("Подписка не найдена. Подпишитесь и нажмите ещё раз.", show_alert=True)
        return

    await callback.answer("Подписка подтверждена! ✅")
    chat_id = callback.message.chat.id
    saved_arg = cat.pop_pending_start(user_id)
    await clear_old_messages(bot, chat_id)
    if saved_arg:
        await process_start_arg(bot, chat_id, user_id, saved_arg)
    else:
        text, markup = cat.build_main_menu_view(user_id, channel_url_or_none())
        await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.callback_query(F.data == "fwd_done")
async def cb_fwd_done(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    await callback.answer()
    await finish_forward_mode(bot, callback.message.chat.id, callback.from_user.id)


@router.callback_query(F.data.startswith("ntf_go:"))
async def cb_notify_go(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    info = PENDING_NOTIFY.pop(callback.from_user.id, None)
    if not info:
        await callback.answer("Уведомление уже обработано.", show_alert=True)
        return
    await callback.answer("Отправляю уведомления...")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    sent, blocked = await notify_subscribers(
        bot, info["code"], info["voice"], info["season"], info["count"]
    )
    await callback.message.answer(f"🔔 Уведомления отправлены: {sent} (заблокировали: {blocked}).")


@router.callback_query(F.data == "ntf_skip")
async def cb_notify_skip(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    PENDING_NOTIFY.pop(callback.from_user.id, None)
    await callback.answer("Без уведомления.")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "bc_cancel")
async def cb_bc_cancel(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    PENDING_BROADCAST.pop(callback.from_user.id, None)
    await callback.answer("Отменено.")
    await callback.message.edit_text("Рассылка отменена.")


@router.callback_query(F.data == "bc_go")
async def cb_bc_go(callback: CallbackQuery, bot: Bot) -> None:
    global BROADCAST_RUNNING
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    draft = PENDING_BROADCAST.pop(callback.from_user.id, None)
    if not draft:
        await callback.answer("Черновик не найден.", show_alert=True)
        return
    if BROADCAST_RUNNING:
        await callback.answer("Рассылка уже идёт.", show_alert=True)
        return

    BROADCAST_RUNNING = True
    await callback.answer("Запущено!")
    await callback.message.edit_text("📣 Рассылка запущена. Отчёт придёт после завершения.")
    asyncio.create_task(run_broadcast(bot, callback.message.chat.id, draft))


@router.callback_query(F.data.startswith("open:"))
async def cb_open_item(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    cat.upsert_user(callback.from_user)
    reset_user_modes(user_id)

    code = callback.data.split(":", maxsplit=1)[1]
    item = cat.load_catalog().get(code)
    if not item:
        await callback.answer("Запись не найдена или удалена.", show_alert=True)
        return

    cooldown = VIDEO_COOLDOWN_SECONDS if item["type"] == "movie" else NAV_COOLDOWN_SECONDS
    if not check_cooldown(user_id, cooldown):
        await callback.answer("Не так быстро ⏳")
        return

    if not await is_subscribed(bot, user_id):
        await callback.answer("Сначала подпишитесь на канал.", show_alert=True)
        await send_subscribe_prompt(bot, chat_id, user_id, code)
        return

    await callback.answer()
    await clear_old_messages(bot, chat_id)
    if item["type"] == "movie":
        await send_movie_video(
            bot,
            chat_id,
            user_id,
            item["msg_id"],
            code,
            cat.format_title(code, item),
            item.get("poster"),
            item=item,
        )
    else:
        await send_series_entry(bot, chat_id, user_id, code)


@router.callback_query(F.data.startswith("vv:"))
async def cb_back_voices(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    code = callback.data.split(":", maxsplit=1)[1]
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    active_menus.pop(callback.message.chat.id, None)
    username = await get_bot_username(bot)
    text, markup = cat.build_voices_view(user_id, code, item, bot_username=username)
    await edit_card_message(callback, bot, text, markup, keep_photo=True)
    await callback.answer()


@router.callback_query(F.data.startswith("v:"))
async def cb_select_voice(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    code, vi = parts[1], int(parts[2])
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    voices = list(item.get("voices", {}).keys())
    if vi >= len(voices):
        await callback.answer("Озвучки обновились, откройте заново.", show_alert=True)
        return

    username = await get_bot_username(bot)
    seasons = cat.sorted_season_keys(item["voices"][voices[vi]])
    if len(seasons) > 1:
        active_menus.pop(callback.message.chat.id, None)
        text, markup = cat.build_seasons_view(user_id, code, item, vi, bot_username=username)
    else:
        text, markup = cat.build_episodes_view(
            user_id, code, item, vi, 0, 0, format_timer_text(), bot_username=username
        )
        active_menus[callback.message.chat.id] = (callback.message.message_id, code, vi, 0)
    await edit_card_message(callback, bot, text, markup, keep_photo=True)
    await callback.answer()


@router.callback_query(F.data.startswith("vs:"))
async def cb_back_seasons(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    code, vi = parts[1], int(parts[2])
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    active_menus.pop(callback.message.chat.id, None)
    username = await get_bot_username(bot)
    text, markup = cat.build_seasons_view(user_id, code, item, vi, bot_username=username)
    await edit_card_message(callback, bot, text, markup, keep_photo=True)
    await callback.answer()


@router.callback_query(F.data.startswith("s:"))
async def cb_select_season_page(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 5 or not all(p.isdigit() for p in parts[2:]):
        await callback.answer()
        return
    code, vi, si, pg = parts[1], int(parts[2]), int(parts[3]), int(parts[4])
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    voices = list(item.get("voices", {}).keys())
    if vi >= len(voices):
        await callback.answer("Озвучки обновились.", show_alert=True)
        return
    seasons = cat.sorted_season_keys(item["voices"][voices[vi]])
    if si >= len(seasons):
        await callback.answer("Сезоны обновились.", show_alert=True)
        return

    username = await get_bot_username(bot)
    text, markup = cat.build_episodes_view(
        user_id, code, item, vi, si, pg, format_timer_text(), bot_username=username
    )
    await edit_card_message(callback, bot, text, markup, keep_photo=True)
    active_menus[callback.message.chat.id] = (callback.message.message_id, code, vi, si)
    await callback.answer()


@router.callback_query(F.data.startswith("e:"))
async def cb_episode_from_menu(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.data:
        return
    cat.upsert_user(callback.from_user)
    parts = callback.data.split(":")
    if len(parts) != 5 or not all(p.isdigit() for p in parts[2:]):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    await send_series_episode(
        callback, bot, parts[1], int(parts[2]), int(parts[3]), int(parts[4]), from_next_btn=False
    )


@router.callback_query(F.data.startswith("n:"))
async def cb_episode_next(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.data:
        return
    cat.upsert_user(callback.from_user)
    parts = callback.data.split(":")
    if len(parts) != 5 or not all(p.isdigit() for p in parts[2:]):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    await send_series_episode(
        callback, bot, parts[1], int(parts[2]), int(parts[3]), int(parts[4]), from_next_btn=True
    )


@router.callback_query(F.data.startswith("c:"))
async def cb_continue_episode(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.data:
        return
    cat.upsert_user(callback.from_user)
    parts = callback.data.split(":")
    if len(parts) != 5 or not all(p.isdigit() for p in parts[2:]):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    await send_series_episode(
        callback,
        bot,
        parts[1],
        int(parts[2]),
        int(parts[3]),
        int(parts[4]),
        from_next_btn=False,
        from_continue=True,
    )


@router.callback_query(F.data.startswith("sub:"))
async def cb_toggle_sub(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    cat.upsert_user(callback.from_user)
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return

    code = callback.data.split(":", maxsplit=1)[1]
    item = cat.load_catalog().get(code)
    if not item:
        await callback.answer("Запись не найдена.", show_alert=True)
        return

    now_sub = cat.toggle_series_subscription(user_id, code)
    if callback.message.reply_markup:
        new_rows = []
        for row in callback.message.reply_markup.inline_keyboard:
            new_row = []
            for btn in row:
                if btn.callback_data == f"sub:{code}":
                    new_row.append(btn.model_copy(update={"text": cat.sub_button_text(item, now_sub)}))
                else:
                    new_row.append(btn)
            new_rows.append(new_row)
        try:
            await callback.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup(inline_keyboard=new_rows)
            )
        except TelegramBadRequest:
            pass

    if now_sub:
        what = "новых выпусков" if item.get("type") == "show" else "новых серий"
        await callback.answer(f"Вы подписались на уведомления о выходе {what}! 🔔")
    else:
        await callback.answer("Уведомления отключены. 🔕")


@router.callback_query(F.data.startswith("ep_"))
async def cb_legacy_episode(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    cat.upsert_user(callback.from_user)
    if not check_cooldown(user_id, VIDEO_COOLDOWN_SECONDS):
        await callback.answer("Не так быстро, подождите секунду ⏳")
        return

    raw_id = callback.data.split("_", maxsplit=1)[1]
    if not raw_id.isdigit():
        await callback.answer("Некорректный ID серии.", show_alert=True)
        return

    chat_id = callback.message.chat.id
    msg_id = int(raw_id)
    try:
        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=msg_id,
            protect_content=True,
        )
        cat.schedule_video_delete(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
        cat.log_view(user_id, f"ep_{msg_id}", msg_id)
        await callback.answer(f"Серия отправлена! Удалится через {format_timer_text()}.")
        new_achs = cat.check_view_achievements(user_id, f"ep_{msg_id}")
        if new_achs:
            await notify_new_achievements(bot, chat_id, new_achs)
    except TelegramBadRequest:
        await callback.answer("Серия не найдена в базе.", show_alert=True)


# ===================== ПОЛЬЗОВАТЕЛЬСКИЕ КОМАНДЫ И ПОИСК =====================

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    chat_id = message.chat.id
    user_id = message.from_user.id
    reset_user_modes(user_id)

    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)

    args = command.args
    if not args:
        text, markup = cat.build_main_menu_view(user_id, channel_url_or_none())
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    if not await is_subscribed(bot, user_id):
        await send_subscribe_prompt(bot, chat_id, user_id, args)
        return

    await process_start_arg(bot, chat_id, user_id, args)


@router.message(Command("menu"))
async def cmd_menu(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    text, markup = cat.build_main_menu_view(message.from_user.id, channel_url_or_none())
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("profile"))
async def cmd_profile(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    username = await get_bot_username(bot)
    text, markup = cat.build_profile_view(
        message.from_user.id, message.from_user.full_name, bot_username=username
    )
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("duo"))
async def cmd_duo(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    text, markup = cat.build_duo_intro_view()
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("catalog"))
async def cmd_catalog(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    text, markup = cat.build_catalog_page_view("new", 0)
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("search"))
async def cmd_search(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    text, markup = cat.build_search_help_view()
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("subs"))
async def cmd_subs(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    text, markup = cat.build_my_subs_view(message.from_user.id)
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("request"))
async def cmd_request(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    reset_user_modes(message.from_user.id)
    USER_REQUEST_MODE.add(message.from_user.id)
    text, markup = cat.build_request_prompt_view()
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("donate"))
async def cmd_donate(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    text, markup = cat.build_donate_view(DONATE_STARS_AMOUNTS, DONATE_DETAILS)
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message()
async def handle_search_and_other(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    chat_id = message.chat.id
    user_id = message.from_user.id

    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)

    query = (message.text or "").strip()

    # --- Обработка мини-отзыва ---
    if user_id in USER_REVIEW_MODE:
        code = USER_REVIEW_MODE.pop(user_id)
        item = cat.load_catalog().get(code)
        back_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ К карточке", callback_data=f"open:{code}")],
                [InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")],
            ]
        )
        if not item:
            text, markup = cat.build_main_menu_view(user_id, channel_url_or_none())
            await send_service_text(bot, chat_id, text, reply_markup=markup)
            return

        if len(query) < 5 or query.startswith("/"):
            USER_REVIEW_MODE[user_id] = code
            text, markup = cat.build_review_prompt_view(code, item)
            await send_service_text(
                bot, chat_id, f"Отзыв слишком короткий (нужно от 5 до 200 символов).\n\n{text}", reply_markup=markup
            )
            return

        now = time.monotonic()
        wait = int(REVIEW_COOLDOWN_SECONDS - (now - last_review_ts.get(user_id, 0.0)))
        if wait > 0:
            await send_service_text(
                bot,
                chat_id,
                f"⏳ Вы недавно уже отправляли отзыв. Попробуйте через {wait} сек.",
                reply_markup=back_kb,
            )
            return

        last_review_ts[user_id] = now
        rev_text = query[:200]
        rev_id = cat.add_review(user_id, code, rev_text)

        user = message.from_user
        name = html.escape(user.full_name or "Зритель")
        uname = f" (@{html.escape(user.username)})" if user.username else ""
        title = html.escape(cat.format_title(code, item))
        admin_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Одобрить", callback_data=f"rev_ok:{rev_id}"),
                    InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rev_no:{rev_id}"),
                ]
            ]
        )
        admin_msg = (
            f"💬 <b>Новый отзыв на модерацию</b>\n\n"
            f"🎬 Тайтл: {cat.item_icon(item)} <b>{title}</b> [<code>{code}</code>]\n"
            f"👤 От: <a href=\"tg://user?id={user_id}\">{name}</a>{uname} [<code>{user_id}</code>]\n"
            f"📝 Текст: «{html.escape(rev_text)}»"
        )
        for admin_id in ADMIN_IDS:
            await send_with_retry(
                lambda aid=admin_id: bot.send_message(
                    chat_id=aid, text=admin_msg, reply_markup=admin_kb, parse_mode="HTML"
                )
            )

        await send_service_text(
            bot,
            chat_id,
            "✅ <b>Отзыв отправлен на проверку!</b>\n\nКак только администратор одобрит его, он появится в карточке.",
            reply_markup=back_kb,
        )
        return

    # --- Обработка комментария о переводе по СБП ---
    if user_id in USER_SBP_MODE:
        USER_SBP_MODE.discard(user_id)
        if not query or query.startswith("/"):
            text, markup = cat.build_main_menu_view(user_id, channel_url_or_none())
            await send_service_text(bot, chat_id, text, reply_markup=markup)
            return
        await send_sbp_notice_to_admins(bot, message.from_user, chat_id, comment=query)
        return

    # --- Обработка заявки из «Стола заказов» ---
    if user_id in USER_REQUEST_MODE:
        USER_REQUEST_MODE.discard(user_id)
        home_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
        )
        if len(query) < 2 or query.startswith("/"):
            USER_REQUEST_MODE.add(user_id)
            text, markup = cat.build_request_prompt_view()
            await send_service_text(
                bot, chat_id, f"Пожалуйста, напишите название текстом (от 2 символов).\n\n{text}", reply_markup=markup
            )
            return

        now = time.monotonic()
        wait = int(REQUEST_COOLDOWN_SECONDS - (now - last_request_ts.get(user_id, 0.0)))
        if wait > 0:
            await send_service_text(
                bot,
                chat_id,
                f"⏳ Вы недавно уже отправляли заявку. Попробуйте ещё раз через {wait} сек.",
                reply_markup=home_kb,
            )
            return

        last_request_ts[user_id] = now
        req_text = query[:500]
        user = message.from_user
        name = html.escape(user.full_name or "Зритель")
        uname = f" (@{html.escape(user.username)})" if user.username else ""

        admin_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Добавлено (уведомить зрителя)", callback_data=f"req_done:{user_id}")],
                [InlineKeyboardButton(text="🗑 Закрыть", callback_data="req_hide")],
            ]
        )
        admin_msg = (
            f"📩 <b>Новая заявка в стол заказов</b>\n\n"
            f"👤 От: <a href=\"tg://user?id={user_id}\">{name}</a>{uname} [<code>{user_id}</code>]\n"
            f"🎬 Запрос: <b>{html.escape(req_text)}</b>"
        )
        for admin_id in ADMIN_IDS:
            await send_with_retry(
                lambda aid=admin_id: bot.send_message(
                    chat_id=aid, text=admin_msg, reply_markup=admin_kb, parse_mode="HTML"
                )
            )

        await send_service_text(
            bot,
            chat_id,
            f"✅ <b>Заявка принята!</b>\n\nВы запросили: <i>{html.escape(req_text)}</i>\n"
            "Как только добавим в базу — бот сразу пришлёт вам уведомление.",
            reply_markup=home_kb,
        )
        return

    # --- Обычный поиск по каталогу ---
    if len(query) < 2 or query.startswith("/"):
        text, markup = cat.build_main_menu_view(user_id, channel_url_or_none())
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    matches = cat.search_catalog_items(query, limit=10)

    if not matches:
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text="📩 Заказать этот фильм/сериал/шоу", callback_data="m:req"))
        builder.row(
            InlineKeyboardButton(text="📺 Сериалы", callback_data="m:cat:series:0"),
            InlineKeyboardButton(text="🎬 Фильмы", callback_data="m:cat:movie:0"),
            InlineKeyboardButton(text="🎭 Шоу", callback_data="m:cat:show:0"),
        )
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        await send_service_text(
            bot,
            chat_id,
            f"По запросу «{html.escape(query)}» ничего не найдено.\n"
            "Вы можете заказать его через кнопку ниже или открыть каталог:",
            reply_markup=builder.as_markup(),
        )
        return

    builder = InlineKeyboardBuilder()
    for code, item in matches:
        builder.row(
            InlineKeyboardButton(
                text=f"{cat.item_icon(item)} {cat.format_title(code, item)}",
                callback_data=f"open:{code}",
            )
        )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))

    await send_service_text(
        bot,
        chat_id,
        f"🔎 Результаты по запросу «{html.escape(query)}»:",
        reply_markup=builder.as_markup(),
    )


# ===================== ЗАПУСК =====================

async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise ValueError("Не задана переменная окружения BOT_TOKEN")

    cat.init_sqlite()
    cat.load_catalog()

    bot = Bot(token=BOT_TOKEN)
    await get_bot_username(bot)

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="🏠 Главное меню"),
            BotCommand(command="duo", description="🎬 Киновечер на двоих"),
            BotCommand(command="profile", description="👤 Мой профиль, ачивки и топ"),
            BotCommand(command="catalog", description="🆕 Каталог и новинки"),
            BotCommand(command="search", description="🔎 Поиск по базе"),
            BotCommand(command="subs", description="🔔 Мои подписки"),
            BotCommand(command="request", description="📩 Заказать фильм, сериал или шоу"),
            BotCommand(command="donate", description="☕ Поддержать проект"),
        ]
    )

    dp = Dispatcher()
    dp.include_router(router)

    worker = asyncio.create_task(deletion_worker(bot))
    try:
        await dp.start_polling(bot)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await bot.session.close()
        cat.close_sqlite()


if __name__ == "__main__":
    asyncio.run(main())