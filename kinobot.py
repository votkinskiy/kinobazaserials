import asyncio
import html
import logging
import os
import re
import sqlite3
import time
from datetime import date, datetime
from difflib import SequenceMatcher

import aiohttp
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
    Message,
    PreCheckoutQuery,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import catalog as cat
from webapp_server import start_webapp_server

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
STORAGE_CHANNEL_ID = -1005965413851  # ID закрытого канала-базы с видео
ADMIN_IDS = {977311156}              # Ваш Telegram ID (можно несколько через запятую)

# Проверка подписки на канал-витрину (можно задать здесь, через env MAIN_CHANNEL_ID/MAIN_CHANNEL_URL или командой /setchannel)
_ENV_CH_ID = os.getenv("MAIN_CHANNEL_ID", "").strip()
MAIN_CHANNEL_ID: int | str | None = (
    int(_ENV_CH_ID) if re.fullmatch(r"-?\d+", _ENV_CH_ID) else (_ENV_CH_ID or None)
)
MAIN_CHANNEL_URL = os.getenv("MAIN_CHANNEL_URL", "").strip()
SUB_CACHE_TTL = 60.0

# Ссылка на Telegram Mini App (HTTPS-домен с Bothost, задаётся в переменной окружения WEBAPP_URL)
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()

# Отслеживание выхода новых серий (TMDB — по желанию, TVMaze работает без ключа)
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()
TRACK_CHECK_INTERVAL_SECONDS = 3 * 3600  # Проверка каждые 3 часа
TRACK_NOTIFY_HOUR_START = 9              # Автонапоминания с 09:00
TRACK_NOTIFY_HOUR_END = 23               # и до 22:59 по времени сервера
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)

DELETE_AFTER_SECONDS = 86400         # Автоудаление видео (24 часа)
VIDEO_COOLDOWN_SECONDS = 1.2
NAV_COOLDOWN_SECONDS = 0.3
BROADCAST_DELAY_SECONDS = 0.05

router = Router()
# =============================================

BOT_USERNAME: str | None = None
last_click_ts: dict[int, float] = {}
SUB_CACHE: dict[int, tuple[bool, float]] = {}
active_menus: dict[int, tuple[int, str, int, int]] = {}
ADMIN_FORWARD_STATE: dict[int, dict] = {}
PENDING_NOTIFY: dict[int, dict] = {}
PENDING_BROADCAST: dict[int, dict] = {}
TRACK_CANDIDATES: dict[str, list[dict]] = {}
BROADCAST_RUNNING = False
RELEASE_NOTIFY_LOCK = asyncio.Lock()


# ===================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ =====================

def check_cooldown(user_id: int, cooldown: float) -> bool:
    now = time.monotonic()
    if now - last_click_ts.get(user_id, 0.0) < cooldown:
        return False
    last_click_ts[user_id] = now
    return True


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
        chat, mid = getattr(origin, "chat", None), getattr(origin, "message_id", None)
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


def build_direct_watch_link(username: str, code: str) -> str:
    if WEBAPP_URL:
        return f"https://t.me/{username}?startapp=watch_{code}"
    return f"https://t.me/{username}?start={code}"


def build_app_card_link(username: str, code: str) -> str:
    return f"https://t.me/{username}?startapp=open_{code}"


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


async def send_main_menu(
    bot: Bot, chat_id: int, user_id: int, full_name: str | None = None
) -> None:
    text, markup = cat.build_main_menu_view(
        user_id,
        full_name=full_name,
        webapp_url=WEBAPP_URL or None,
    )
    menu_photo = cat.get_setting("menu_photo")
    if menu_photo:
        try:
            await send_service_photo(bot, chat_id, menu_photo, text, reply_markup=markup)
            return
        except TelegramBadRequest as exc:
            logging.warning("Не удалось отправить картинку главного меню: %s", exc)
    await send_service_text(bot, chat_id, text, reply_markup=markup)


async def notify_new_achievements(bot: Bot, chat_id: int, new_achs: list[str]) -> None:
    if not new_achs:
        return
    lines = ["🏅 <b>Открыта новая ачивка!</b>"]
    for aid in new_achs:
        emoji, title, desc = cat.ACHIEVEMENTS[aid]
        lines.append(f"• {emoji} <b>{title}</b> — {desc}")
    kb = cat.build_return_app_markup("🍿 Открыть профиль в приложении", WEBAPP_URL or None)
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


async def send_long_message(
    message: Message, lines: list[str], parse_mode: str | None = None
) -> None:
    chunk: list[str] = []
    size = 0
    for line in lines:
        add_len = len(line) + 1
        if chunk and size + add_len > 3800:
            await message.answer("\n".join(chunk), parse_mode=parse_mode)
            chunk, size = [line], len(line)
        else:
            chunk.append(line)
            size += add_len
    if chunk:
        await message.answer("\n".join(chunk), parse_mode=parse_mode)


def get_active_channel() -> tuple[int | str | None, str | None]:
    return cat.get_required_channel(MAIN_CHANNEL_ID, MAIN_CHANNEL_URL)


async def is_subscribed(bot: Bot, user_id: int, force: bool = False) -> bool:
    if user_id in ADMIN_IDS or cat.is_vip(user_id):
        return True
    ch_id, _ = get_active_channel()
    if not ch_id:
        return True
    now = time.monotonic()
    if not force:
        cached = SUB_CACHE.get(user_id)
        if cached and now < cached[1]:
            return cached[0]
    try:
        member = await bot.get_chat_member(chat_id=ch_id, user_id=user_id)
        status = member.status.value if hasattr(member.status, "value") else str(member.status)
        ok = (status in ("creator", "administrator", "member")) or (
            status == "restricted" and bool(getattr(member, "is_member", False))
        )
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        logging.error(
            "Ошибка проверки подписки на %s (убедитесь, что бот админ канала): %s",
            ch_id,
            exc,
        )
        ok = False
    SUB_CACHE[user_id] = (ok, now + SUB_CACHE_TTL)
    return ok


async def send_subscribe_prompt(bot: Bot, chat_id: int, user_id: int, arg: str) -> None:
    _, ch_url = get_active_channel()
    if not ch_url:
        await send_main_menu(bot, chat_id, user_id)
        return
    cat.save_pending_start(user_id, arg)
    builder = InlineKeyboardBuilder()
    builder.button(text="📢 Перейти в канал", url=ch_url)
    builder.button(text="🔄 Проверить", callback_data="chk_sub")
    builder.adjust(1)
    await send_service_text(
        bot,
        chat_id,
        "Для открытия этого раздела подпишитесь на наш канал и нажмите «Проверить».",
        reply_markup=builder.as_markup(),
    )


# ===================== ОПЛАТА TELEGRAM STARS (VIP И ДОНАТЫ) =====================

@router.pre_checkout_query()
async def handle_pre_checkout(query: PreCheckoutQuery) -> None:
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def handle_successful_payment(message: Message, bot: Bot) -> None:
    sp = message.successful_payment
    if not sp or not message.from_user:
        return
    user_id = message.from_user.id
    payload = sp.invoice_payload or ""
    cat.upsert_user(message.from_user)
    cat.unlock_achievement(user_id, "patron")

    if payload.startswith("vip:"):
        parts = payload.split(":")
        days = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 30
        until_ts = cat.grant_vip(user_id, days=days)
        until_str = datetime.fromtimestamp(until_ts).strftime("%d.%m.%Y")
        await message.answer(
            f"👑 <b>VIP-доступ активирован до {until_str}!</b>\n\n"
            "Теперь все фильмы и серии приходят без защиты — их можно скачивать и пересылать друзьям 🍿",
            reply_markup=cat.build_return_app_markup("🍿 Вернуться в приложение", WEBAPP_URL or None),
            parse_mode="HTML",
        )
        fname = html.escape(message.from_user.first_name or "Зритель")
        uname = f" (@{html.escape(message.from_user.username)})" if message.from_user.username else ""
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(
                    chat_id=aid,
                    text=f"💰 <b>Новая покупка VIP!</b>\n👤 <a href=\"tg://user?id={user_id}\">{fname}</a>{uname} [<code>{user_id}</code>]\n⭐ {sp.total_amount} Stars · до {until_str}",
                    parse_mode="HTML",
                )
            except Exception:
                pass
    else:
        await message.answer(
            "☕ <b>Спасибо за поддержку проекта!</b>\nВам открыта ачивка «☕ Меценат».",
            reply_markup=cat.build_return_app_markup("🍿 Вернуться в приложение", WEBAPP_URL or None),
            parse_mode="HTML",
        )


# ===================== ТРЕКЕР ВЫХОДА НОВЫХ СЕРИЙ =====================

async def fetch_json(
    session: aiohttp.ClientSession, url: str, params: dict | None = None
) -> dict | list | None:
    try:
        async with session.get(url, params=params, timeout=HTTP_TIMEOUT) as resp:
            if resp.status != 200:
                logging.warning("HTTP %s от %s", resp.status, url)
                return None
            return await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        logging.warning("Ошибка запроса %s: %s", url, exc)
        return None


def _score_candidate(query: str, target_year: int | None, cand: dict) -> float:
    qn = cat.normalize_search_title(query)
    if not qn:
        return 0.0
    titles = [cand.get("ext_title") or "", cand.get("orig_title") or ""]
    best = 0.0
    for t in titles:
        tn = cat.normalize_search_title(t)
        if not tn:
            continue
        if tn == qn:
            best = max(best, 1.0)
        else:
            best = max(best, SequenceMatcher(None, qn, tn).ratio())
    ext_year = cand.get("ext_year") or ""
    if target_year and ext_year.isdigit():
        diff = abs(int(ext_year) - target_year)
        if diff == 0:
            best += 0.12
        elif diff == 1:
            best += 0.04
        elif diff > 1:
            best -= 0.45
    return best


async def search_tmdb(
    session: aiohttp.ClientSession, query: str, year: int | None = None
) -> list[dict]:
    if not TMDB_API_KEY or not query.strip():
        return []
    data = await fetch_json(
        session,
        "https://api.themoviedb.org/3/search/tv",
        params={
            "api_key": TMDB_API_KEY,
            "query": query.strip(),
            "language": "ru-RU",
            "include_adult": "false",
        },
    )
    if not isinstance(data, dict):
        return []
    results = []
    for r in (data.get("results") or [])[:5]:
        rid = r.get("id")
        if rid is None:
            continue
        cand = {
            "source": "tmdb",
            "ext_id": str(rid),
            "ext_title": r.get("name") or r.get("original_name") or "",
            "orig_title": r.get("original_name") or "",
            "ext_year": (r.get("first_air_date") or "")[:4],
        }
        cand["score"] = _score_candidate(query, year, cand)
        results.append(cand)
    return results


async def search_tvmaze(
    session: aiohttp.ClientSession, query: str, year: int | None = None
) -> list[dict]:
    if not query.strip():
        return []
    data = await fetch_json(
        session,
        "https://api.tvmaze.com/search/shows",
        params={"q": query.strip()},
    )
    if not isinstance(data, list):
        return []
    results = []
    for row in data[:5]:
        show = row.get("show") or {}
        sid = show.get("id")
        if sid is None:
            continue
        cand = {
            "source": "tvmaze",
            "ext_id": str(sid),
            "ext_title": show.get("name") or "",
            "orig_title": show.get("name") or "",
            "ext_year": (show.get("premiered") or "")[:4],
        }
        cand["score"] = _score_candidate(query, year, cand)
        results.append(cand)
    return results


async def search_show_candidates(
    session: aiohttp.ClientSession, query: str, year: int | None = None, limit: int = 5
) -> list[dict]:
    tmdb_res, tvm_res = await asyncio.gather(
        search_tmdb(session, query, year=year),
        search_tvmaze(session, query, year=year),
    )
    combined = tmdb_res + tvm_res
    combined.sort(
        key=lambda c: (round(c.get("score", 0.0), 3), 1 if c["source"] == "tmdb" else 0),
        reverse=True,
    )
    return combined[:limit]


def _clean_code_query(code: str) -> str:
    return re.sub(r"[_-]+", " ", code).strip()


async def auto_match_item(
    session: aiohttp.ClientSession, code: str, item: dict
) -> dict | None:
    title = str(item.get("title") or "").strip()
    year = item.get("year")
    queries = []
    if title:
        queries.append(title)
    code_q = _clean_code_query(code)
    if len(code_q) >= 3 and re.search(r"[a-zA-Z]", code_q) and code_q.lower() != title.lower():
        queries.append(code_q)

    best: dict | None = None
    for q in queries:
        cands = await search_show_candidates(session, q, year=year, limit=5)
        if cands:
            top = cands[0]
            if top.get("score", 0.0) >= 0.78:
                if best is None or top["score"] > best["score"]:
                    best = top
                    if best["score"] >= 1.0:
                        break
    if best:
        cat.upsert_tracker(
            code,
            source=best["source"],
            ext_id=best["ext_id"],
            ext_title=best["ext_title"],
            ext_year=best.get("ext_year") or None,
            reset_notify=False,
        )
        return best

    cat.set_tracker_status(code, "unmatched", note="Не найден автоматически")
    return None


async def fetch_latest_aired(
    session: aiohttp.ClientSession, source: str, ext_id: str
) -> dict | None:
    today_iso = date.today().isoformat()
    if source == "tmdb":
        if not TMDB_API_KEY:
            return None
        data = await fetch_json(
            session,
            f"https://api.themoviedb.org/3/tv/{ext_id}",
            params={"api_key": TMDB_API_KEY, "language": "ru-RU"},
        )
        if not isinstance(data, dict):
            return None
        last_ep = data.get("last_episode_to_air")
        next_ep = data.get("next_episode_to_air")
        if not isinstance(last_ep, dict):
            return {"aired": None, "next": next_ep, "status": data.get("status")}
        s_num = int(last_ep.get("season_number") or 0)
        e_num = int(last_ep.get("episode_number") or 0)
        air_d = str(last_ep.get("air_date") or "")
        if s_num < 1 or e_num < 1 or (air_d and air_d > today_iso):
            return {"aired": None, "next": next_ep, "status": data.get("status")}
        return {
            "aired": (s_num, e_num, air_d, str(last_ep.get("name") or "")),
            "next": (
                (
                    int(next_ep.get("season_number") or 0),
                    int(next_ep.get("episode_number") or 0),
                    str(next_ep.get("air_date") or ""),
                )
                if isinstance(next_ep, dict)
                else None
            ),
            "status": data.get("status"),
        }

    if source == "tvmaze":
        eps = await fetch_json(session, f"https://api.tvmaze.com/shows/{ext_id}/episodes")
        if not isinstance(eps, list):
            return None
        aired_list: list[tuple[int, int, str, str]] = []
        future_list: list[tuple[str, int, int]] = []
        for ep in eps:
            if not isinstance(ep, dict):
                continue
            if str(ep.get("type") or "regular") != "regular":
                continue
            s_num = ep.get("season")
            e_num = ep.get("number")
            air_d = str(ep.get("airdate") or "")
            if not isinstance(s_num, int) or not isinstance(e_num, int) or s_num < 1 or e_num < 1:
                continue
            if not air_d:
                continue
            if air_d <= today_iso:
                aired_list.append((s_num, e_num, air_d, str(ep.get("name") or "")))
            else:
                future_list.append((air_d, s_num, e_num))
        aired = max(aired_list, key=lambda x: (x[0], x[1])) if aired_list else None
        nxt = None
        if future_list:
            f_date, f_s, f_e = min(future_list, key=lambda x: x[0])
            nxt = (f_s, f_e, f_date)
        return {"aired": aired, "next": nxt, "status": None}

    return None


def _tracker_action_markup(code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⏳ Напомнить завтра", callback_data=f"trk_snz:{code}"),
                InlineKeyboardButton(text="✅ Ок, не напоминать", callback_data=f"trk_ok:{code}"),
            ],
            [
                InlineKeyboardButton(text="🔕 Отключить слежку", callback_data=f"trk_off:{code}"),
                InlineKeyboardButton(text="📡 Все отслеживаемые", callback_data="trk:list:0"),
            ],
        ]
    )


async def _send_admin_reminder(bot: Bot, text: str, code: str) -> None:
    markup = _tracker_action_markup(code)
    for admin_id in ADMIN_IDS:
        await send_with_retry(
            lambda aid=admin_id: bot.send_message(
                chat_id=aid, text=text, reply_markup=markup, parse_mode="HTML"
            )
        )


async def check_all_trackers(bot: Bot, force_notify: bool = False) -> tuple[int, int]:
    catalog_data = cat.load_catalog()
    trackers = cat.get_all_trackers()
    now_ts = time.time()
    now_dt = datetime.now()
    today_iso = now_dt.date().isoformat()
    today_wd = now_dt.weekday()
    in_quiet_hours = not (TRACK_NOTIFY_HOUR_START <= now_dt.hour < TRACK_NOTIFY_HOUR_END)

    checked = notified = 0
    async with aiohttp.ClientSession() as session:
        for code, item in catalog_data.items():
            if not cat.is_episodic(item):
                continue
            tr = trackers.get(code)
            if not tr or tr["source"] in ("disabled", "unmatched"):
                continue

            if not force_notify:
                if in_quiet_hours or tr["snooze_until"] > now_ts:
                    continue

            snooze_due = (not force_notify) and (0 < tr["snooze_until"] <= now_ts)
            season_counts, max_s, max_ep = cat.get_uploaded_progress(item)
            subs_cnt = len(cat.get_series_subscribers(code))
            subs_line = f"\n🔔 Подписчиков ждут: <b>{subs_cnt}</b>" if subs_cnt else ""
            title_html = html.escape(cat.format_title(code, item))
            unit = cat.ep_word(item, "cap")
            icon = cat.item_icon(item)

            if tr["source"] == "schedule":
                checked += 1
                days_raw = [int(d) for d in (tr["schedule_days"] or "").split(",") if d.isdigit()]
                if not days_raw:
                    continue
                should_notify = snooze_due or (
                    today_wd in days_raw and (force_notify or tr["last_notified_date"] != today_iso)
                )
                if not should_notify:
                    continue

                prog = f"Сезон {max_s}, {unit} {max_ep}" if max_s else "пока пусто"
                text = (
                    f"📅 <b>Напоминание по расписанию ({cat.format_weekdays(tr['schedule_days'])})!</b>\n\n"
                    f"{icon} <b>{title_html}</b> [<code>{code}</code>]\n"
                    f"Сегодня день выхода нового {'выпуска' if item['type'] == 'show' else 'эпизода'}.\n"
                    f"📂 Сейчас в боте: {prog}{subs_line}"
                )
                await _send_admin_reminder(bot, text, code)
                cat.mark_tracker_notified(code, max_s, max_ep, date_str=today_iso)
                notified += 1
                continue

            if tr["source"] in ("tmdb", "tvmaze") and tr["ext_id"]:
                checked += 1
                info = await fetch_latest_aired(session, tr["source"], tr["ext_id"])
                if not info or not info.get("aired"):
                    cat.update_tracker_check(code, note="Нет данных о вышедших сериях")
                    continue

                aired_s, aired_ep, air_d, ep_name = info["aired"]
                if aired_s in season_counts:
                    uploaded_in_s = season_counts[aired_s]
                    ahead = aired_ep > uploaded_in_s
                else:
                    uploaded_in_s = 0
                    ahead = aired_s > max_s

                if not ahead:
                    cat.update_tracker_check(code, note=f"Актуально (в сети S{aired_s}E{aired_ep})", clear_snooze=True)
                    continue

                already_notified = (aired_s, aired_ep) <= (
                    tr["last_notified_season"],
                    tr["last_notified_ep"],
                )
                if not force_notify and not snooze_due and already_notified:
                    cat.update_tracker_check(code, note=f"В сети S{aired_s}E{aired_ep} (уведомлено)")
                    continue

                src_label = "TMDB" if tr["source"] == "tmdb" else "TVMaze"
                missing = aired_ep - uploaded_in_s
                ep_title_line = f"\n📝 «{html.escape(ep_name)}»" if ep_name else ""
                date_line = f" (выход: {air_d})" if air_d else ""
                if uploaded_in_s > 0 and missing > 1:
                    diff_line = f"В сети до: <b>Сезон {aired_s}, {unit} {aired_ep}</b>{date_line}\nУ вас в базе: <b>{uploaded_in_s}</b> (не хватает: <b>{missing}</b>)"
                else:
                    have_txt = f"Сезон {aired_s}, {unit} {uploaded_in_s}" if uploaded_in_s else (f"Сезон {max_s}, {unit} {max_ep}" if max_s else "пусто")
                    diff_line = f"Вышло: <b>Сезон {aired_s}, {unit} {aired_ep}</b>{date_line}\nУ вас в базе: <b>{have_txt}</b>"

                text = (
                    f"🆕 <b>Вышла новая {'серия' if item['type'] != 'show' else 'серия/выпуск'}!</b> ({src_label})\n\n"
                    f"{icon} <b>{title_html}</b> [<code>{code}</code>]\n"
                    f"{diff_line}{ep_title_line}{subs_line}"
                )
                await _send_admin_reminder(bot, text, code)
                cat.mark_tracker_notified(code, aired_s, aired_ep, date_str=today_iso)
                notified += 1
                await asyncio.sleep(0.3)

    return checked, notified


async def auto_link_and_announce(bot: Bot, admin_chat_id: int, code: str) -> None:
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        return
    async with aiohttp.ClientSession() as session:
        matched = await auto_match_item(session, code, item)
    if matched:
        src_name = "TMDB" if matched["source"] == "tmdb" else "TVMaze"
        yr = f" ({matched['ext_year']})" if matched.get("ext_year") else ""
        await send_with_retry(
            lambda: bot.send_message(
                chat_id=admin_chat_id,
                text=(
                    f"📡 <b>Автослежка подключена!</b>\n"
                    f"{cat.item_icon(item)} <code>{code}</code> → <b>{html.escape(matched['ext_title'])}{yr}</b> ({src_name})\n"
                    f"<i>Если определил не то — поправь командой</i> <code>/track {code} название</code>"
                ),
                parse_mode="HTML",
            )
        )
    else:
        await send_with_retry(
            lambda: bot.send_message(
                chat_id=admin_chat_id,
                text=(
                    f"🟡 Не удалось автоматически найти <code>{code}</code> в базах сериалов.\n"
                    f"• Указать вручную: <code>/track {code} название</code>\n"
                    f"• Или поставить напоминание по дням: <code>/track_day {code} пт</code>"
                ),
                parse_mode="HTML",
            )
        )


# ===================== ФОНОВЫЕ ЗАДАЧИ =====================

async def tracker_worker(bot: Bot) -> None:
    await asyncio.sleep(60)
    while True:
        try:
            checked, notified = await check_all_trackers(bot, force_notify=False)
            logging.info("Проверка новых серий: проверено %d, напоминаний %d", checked, notified)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.error("Ошибка в tracker_worker: %s", exc)
        await asyncio.sleep(TRACK_CHECK_INTERVAL_SECONDS)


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
    text = f"{'🔔 <b>Новые выпуски!</b>' if is_show else '🔔 <b>Новые серии!</b>'}\n{cat.item_icon(item)} {title}{extra}"
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="▶️ Смотреть сейчас", callback_data=f"open:{code}"))
    builder.row(cat.make_app_button("🍿 Открыть приложение", WEBAPP_URL or None))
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


async def notify_all_new_release(
    bot: Bot,
    code: str,
    admin_chat_id: int | None = None,
    force: bool = False,
) -> tuple[int, int, int]:
    item = cat.load_catalog().get(code)
    if not item:
        return 0, 0, 0
    if not force:
        if not cat.is_auto_release_notify_enabled() or cat.is_release_notified(code):
            return 0, 0, 0

    async with RELEASE_NOTIFY_LOCK:
        item = cat.load_catalog().get(code)
        if not item:
            return 0, 0, 0
        if not force and cat.is_release_notified(code):
            return 0, 0, 0

        cat.mark_release_notified(code)
        user_ids = cat.get_active_user_ids()
        if not user_ids:
            return 0, 0, 0
        ch_id_rel, _ = get_active_channel()

        item_type = item.get("type")
        if item_type == "movie":
            header = "🆕 <b>Новый фильм в КИНОБАЗЕ!</b>"
        elif item_type == "show":
            header = "🆕 <b>Новое шоу в КИНОБАЗЕ!</b>"
        elif item_type == "cartoons":
            header = (
                "🆕 <b>Новый мультфильм в КИНОБАЗЕ!</b>"
                if cat.is_single_video(item)
                else "🆕 <b>Новый мультсериал в КИНОБАЗЕ!</b>"
            )
        else:
            header = "🆕 <b>Новый сериал в КИНОБАЗЕ!</b>"

        title = html.escape(cat.format_title(code, item))
        extra_parts = []
        if item.get("rating") is not None:
            extra_parts.append(f"⭐ Рейтинг: <b>{item['rating']:.1f}</b>")
        if item.get("genres"):
            extra_parts.append(f"🏷 Жанры: {html.escape(', '.join(item['genres']))}")
        if cat.is_episodic(item):
            ep_cnt = cat.count_series_episodes(item)
            if ep_cnt > 0:
                extra_parts.append(f"📂 Доступно {cat.ep_word(item, 'gen_pl')}: <b>{ep_cnt}</b>")
        extra = ("\n" + "\n".join(extra_parts)) if extra_parts else ""

        text = f"{header}\n\n{cat.item_icon(item)} <b>{title}</b>{extra}\n\nУже доступно для просмотра 🍿"
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text="▶️ Смотреть сейчас", callback_data=f"open:{code}"))
        builder.row(cat.make_app_button("🍿 Открыть приложение", WEBAPP_URL or None))
        markup = builder.as_markup()

        poster = item.get("poster")
        sent = blocked = failed = 0
        for uid in user_ids:
            if ch_id_rel and not await is_subscribed(bot, uid):
                continue
            if poster:
                ok, is_blk = await send_with_retry(
                    lambda u=uid, p=poster: bot.send_photo(
                        chat_id=u, photo=p, caption=text, reply_markup=markup, parse_mode="HTML"
                    )
                )
                if not ok and not is_blk:
                    ok, is_blk = await send_with_retry(
                        lambda u=uid: bot.send_message(
                            chat_id=u, text=text, reply_markup=markup, parse_mode="HTML"
                        )
                    )
            else:
                ok, is_blk = await send_with_retry(
                    lambda u=uid: bot.send_message(
                        chat_id=u, text=text, reply_markup=markup, parse_mode="HTML"
                    )
                )

            if ok:
                sent += 1
            elif is_blk:
                blocked += 1
                cat.mark_user_blocked(uid)
            else:
                failed += 1
            await asyncio.sleep(BROADCAST_DELAY_SECONDS)

        if admin_chat_id is not None:
            fail_line = f"\n• Других ошибок: {failed}" if failed else ""
            await send_with_retry(
                lambda: bot.send_message(
                    chat_id=admin_chat_id,
                    text=(
                        f"📢 <b>Уведомление о новинке разослано!</b>\n"
                        f"{cat.item_icon(item)} {title} [<code>{html.escape(code)}</code>]\n"
                        f"• Доставлено: {sent}\n"
                        f"• Заблокировали бота: {blocked}{fail_line}"
                    ),
                    parse_mode="HTML",
                )
            )
        return sent, blocked, failed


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
            text=f"📣 Рассылка завершена.\n• Доставлено: {sent}\n• Заблокировали бота: {blocked}\n• Других ошибок: {failed}",
        )
    finally:
        BROADCAST_RUNNING = False


# ===================== ВЫДАЧА КОНТЕНТА (ИЗ ПРИЛОЖЕНИЯ И ПО ССЫЛКАМ) =====================

async def send_series_entry(bot: Bot, chat_id: int, user_id: int, code: str) -> None:
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await send_service_text(
            bot, chat_id, "Запись не найдена в базе.", reply_markup=cat.build_return_app_markup(webapp_url=WEBAPP_URL or None)
        )
        return
    voices = list(item.get("voices", {}).keys())
    if not voices:
        await send_service_text(
            bot, chat_id, "Здесь пока нет добавленных видео.", reply_markup=cat.build_return_app_markup(webapp_url=WEBAPP_URL or None)
        )
        return

    poster = item.get("poster")

    async def _send(text: str, markup: InlineKeyboardMarkup) -> Message:
        if poster:
            return await send_service_photo(bot, chat_id, poster, text, reply_markup=markup)
        return await send_service_text(bot, chat_id, text, reply_markup=markup)

    if len(voices) > 1:
        text, markup = cat.build_voices_view(user_id, code, item, webapp_url=WEBAPP_URL or None)
        await _send(text, markup)
        return
    seasons = cat.sorted_season_keys(item["voices"][voices[0]])
    if len(seasons) > 1:
        text, markup = cat.build_seasons_view(user_id, code, item, 0, webapp_url=WEBAPP_URL or None)
        await _send(text, markup)
        return

    text, markup = cat.build_episodes_view(
        user_id, code, item, 0, 0, 0, format_timer_text(), webapp_url=WEBAPP_URL or None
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
) -> bool:
    return_kb = cat.build_return_app_markup("🍿 Вернуться в приложение", WEBAPP_URL or None)
    vip = cat.is_vip(user_id)
    try:
        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=msg_id,
            protect_content=not vip,
            reply_markup=return_kb,
        )
        cat.schedule_video_delete(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
        cat.log_view(user_id, stat_code, msg_id)
        new_achs = cat.check_view_achievements(user_id, stat_code)
        if new_achs:
            await notify_new_achievements(bot, chat_id, new_achs)
        return True
    except TelegramBadRequest:
        await send_service_text(
            bot,
            chat_id,
            "Файл не найден в базе. Возможно, он был удалён.",
            reply_markup=return_kb,
        )
        return False


async def deliver_from_webapp(bot: Bot, user_id: int, code: str) -> None:
    if not await is_subscribed(bot, user_id):
        return
    chat_id = user_id
    await clear_old_messages(bot, chat_id)

    item = cat.load_catalog().get(code)
    if not item:
        await send_service_text(
            bot,
            chat_id,
            "Запись не найдена в базе.",
            reply_markup=cat.build_return_app_markup(webapp_url=WEBAPP_URL or None),
        )
        return

    if cat.is_single_video(item):
        await send_movie_video(
            bot, chat_id, user_id, item["msg_id"], code, cat.format_title(code, item), item.get("poster")
        )
    else:
        await send_series_entry(bot, chat_id, user_id, code)


async def process_start_arg(bot: Bot, chat_id: int, user_id: int, arg: str) -> None:
    clean = arg.strip()
    if clean.lower() == "menu":
        await send_main_menu(bot, chat_id, user_id)
        return

    if not await is_subscribed(bot, user_id):
        await send_main_menu(bot, chat_id, user_id)
        return

    content_type, data = cat.parse_start_arg(clean)
    if content_type == "invalid" or not data:
        await send_main_menu(bot, chat_id, user_id)
        return

    if content_type == "catalog_movie":
        code = data[0]
        item = cat.load_catalog().get(code)
        if not item:
            await send_main_menu(bot, chat_id, user_id)
            return
        await send_movie_video(
            bot, chat_id, user_id, item["msg_id"], code, cat.format_title(code, item), item.get("poster")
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
    builder.row(cat.make_app_button("🍿 Вернуться в приложение", WEBAPP_URL or None))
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
) -> None:
    if not isinstance(callback.message, Message):
        return
    user_id, chat_id = callback.from_user.id, callback.message.chat.id
    if not check_cooldown(user_id, VIDEO_COOLDOWN_SECONDS):
        await callback.answer("Не так быстро, подождите секунду ⏳")
        return
    if not await is_subscribed(bot, user_id):
        await callback.answer("Доступно подписчикам канала.", show_alert=True)
        return

    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    voices = list(item.get("voices", {}).keys())
    if voice_idx >= len(voices):
        await callback.answer("Озвучка обновилась, откройте заново.", show_alert=True)
        return
    seasons = cat.sorted_season_keys(item["voices"][voices[voice_idx]])
    if season_idx >= len(seasons):
        await callback.answer("Список сезонов обновился, откройте заново.", show_alert=True)
        return
    eps = item["voices"][voices[voice_idx]][seasons[season_idx]]
    if ep_idx >= len(eps):
        await callback.answer("Список обновился, откройте заново.", show_alert=True)
        return

    msg_id = eps[ep_idx]
    next_markup = cat.build_next_episode_markup(
        code, item, voice_idx, season_idx, ep_idx, webapp_url=WEBAPP_URL or None
    )
    vip = cat.is_vip(user_id)
    try:
        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=msg_id,
            protect_content=not vip,
            reply_markup=next_markup,
        )
    except TelegramBadRequest:
        await callback.answer("Видео не найдено в базе.", show_alert=True)
        return

    cat.schedule_video_delete(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
    cat.mark_watched(user_id, code, msg_id)
    cat.log_view(user_id, code, msg_id)
    await callback.answer(
        f"{cat.ep_word(item, 'cap')} {ep_idx + 1} {'отправлен' if item['type'] == 'show' else 'отправлена'}! Удалится через {format_timer_text()}."
    )

    page = ep_idx // cat.EPISODES_PER_PAGE
    if from_next_btn:
        try:
            await callback.message.edit_reply_markup(
                reply_markup=cat.build_return_app_markup("🍿 Вернуться в приложение", WEBAPP_URL or None)
            )
        except TelegramBadRequest:
            pass
        info = active_menus.get(chat_id)
        if info and info[1] == code and info[2] == voice_idx and info[3] == season_idx:
            updated_kb = cat.build_episodes_keyboard(
                user_id, code, item, voice_idx, season_idx, page, webapp_url=WEBAPP_URL or None
            )
            try:
                await bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=info[0], reply_markup=updated_kb
                )
            except TelegramBadRequest:
                pass
    else:
        updated_kb = cat.build_episodes_keyboard(
            user_id, code, item, voice_idx, season_idx, page, webapp_url=WEBAPP_URL or None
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
            [InlineKeyboardButton(text="🟢 Онлайн и подписчики", callback_data="adm:online")],
            [InlineKeyboardButton(text="📊 Просмотры за сегодня (кто и что)", callback_data="adm:today:users:0")],
            [InlineKeyboardButton(text="📡 Отслеживание новых серий", callback_data="trk:list:0")],
        ]
    )
    await message.answer(
        "<b>Команды администратора</b>\n\n"
        "• <code>/online</code> — онлайн и подписчики бота\n"
        "• <code>/vip user_id [дней]</code> — выдать VIP (по умолчанию 30 дн.)\n"
        "• <code>/unvip user_id</code> — снять VIP\n"
        "• <code>/setchannel ID ссылка</code> — канал для проверки подписки (<code>del</code> — выкл)\n"
        "• <code>/tracked</code> — список сериалов/шоу и статус слежки\n"
        "• <code>/track код [название]</code> — найти и привязать вручную в TMDB/TVMaze\n"
        "• <code>/track_day код пт</code> — напоминать по дням недели (можно: <code>вт, пт</code>)\n"
        "• <code>/track_check</code> — проверить выход новых серий прямо сейчас\n"
        "• <code>/untrack код</code> — отключить слежку за сериалом\n"
        "• <code>/setmenu</code> — картинка главного меню (<code>/setmenu del</code> — удалить)\n"
        "• <code>/add код [s2] 10-14 [| Название | год]</code> — добавить сериал (можно в подписи к фото)\n"
        "• <code>/addsh код [s2] 10-14 [| Название | год]</code> — добавить шоу (можно в подписи к фото)\n"
        "• <code>/addc код ID | Название | год</code> — добавить мультфильм (можно в подписи к фото)\n"
        "• <code>/addcs код [s2] 10-14 [| Название | год]</code> — добавить мультсериал (можно в подписи к фото)\n"
        "• <code>/addv код | Озвучка | сезон | 10-14</code> — добавить серии/выпуски в озвучку\n"
        "• <code>/addm код ID | Название | год</code> — добавить фильм (можно в подписи к фото)\n"
        "• <code>/announce код</code> — разослать всем уведомление о новинке вручную\n"
        "• <code>/autonotify [on|off]</code> — вкл/выкл автоуведомления о новых публикациях\n"
        "• <code>/poster код</code> — задать обложку (<code>/poster код del</code> — удалить)\n"
        "• <code>/trailer код YouTube_ссылка</code> — добавить трейлер (<code>del</code> — удалить)\n"
        "• <code>/genres код Боевик, Фантастика</code> — задать жанры (<code>del</code> — очистить)\n"
        "• <code>/rating код 8.4</code> — задать рейтинг 0–10 (<code>del</code> — очистить)\n"
        "• <code>/meta код 8.4 | Боевик, Фантастика</code> — рейтинг и жанры одной командой\n"
        "• <code>/title код Название | год</code> — изменить название и год\n"
        "• <code>/fwd код [s2] [| Озвучка]</code> — пересылка видео (<code>/fwdsh</code> — шоу, <code>/fwdc</code> — мультсериал, <code>/done</code> — завершить)\n"
        "• <code>/info код</code> — подробности, обложка, сезоны и все ID\n"
        "• <code>/list</code> — весь каталог\n"
        "• <code>/del_ep код [s2] номер</code> — удалить одну серию/выпуск\n"
        "• <code>/del код</code> — удалить запись целиком\n"
        "• <code>/stats</code> — общая статистика бота\n"
        "• <code>/today</code> — кто и что смотрел сегодня\n"
        "• <code>/broadcast текст</code> — рассылка (или ответом на пост)\n"
        "• <code>/backup</code> — скачать резервные копии базы",
        reply_markup=kb,
        parse_mode="HTML",
    )


@router.message(Command("vip"))
async def admin_grant_vip(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: <code>/vip user_id [дней]</code>\nПример: <code>/vip 123456789 30</code>", parse_mode="HTML")
        return
    parts = command.args.strip().split()
    if not parts[0].isdigit():
        await message.answer("Укажите числовой Telegram ID пользователя.")
        return
    uid = int(parts[0])
    days = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 30
    until_ts = cat.grant_vip(uid, days=days)
    until_str = datetime.fromtimestamp(until_ts).strftime("%d.%m.%Y")
    await message.answer(f"👑 VIP выдан пользователю <code>{uid}</code> до <b>{until_str}</b> ({days} дн.).", parse_mode="HTML")
    try:
        await bot.send_message(
            chat_id=uid,
            text=f"👑 <b>Вам выдан VIP-доступ до {until_str}!</b>\nТеперь вы можете скачивать и пересылать видео из бота 🍿",
            parse_mode="HTML",
        )
    except Exception:
        pass


@router.message(Command("unvip"))
async def admin_revoke_vip(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Формат: <code>/unvip user_id</code>", parse_mode="HTML")
        return
    uid = int(command.args.strip())
    cat.revoke_vip(uid)
    await message.answer(f"VIP снят с пользователя <code>{uid}</code>.", parse_mode="HTML")


@router.message(Command("setchannel", "channel"))
async def admin_set_channel(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    raw = (command.args or "").strip()
    if not raw:
        ch_id, ch_url = get_active_channel()
        if ch_id:
            await message.answer(
                f"🛡 <b>Проверка подписки на канал включена</b>\n\n"
                f"• ID / username: <code>{html.escape(str(ch_id))}</code>\n"
                f"• Ссылка: {html.escape(ch_url or 'не задана')}\n\n"
                "Неподписанные пользователи видят только белый режим (каталог и трейлеры без кнопки «Смотреть»).\n\n"
                "• Изменить: <code>/setchannel -100... https://t.me/+...</code>\n"
                "• Отключить: <code>/setchannel del</code>",
                parse_mode="HTML",
            )
        else:
            await message.answer(
                "🔓 <b>Проверка подписки на канал выключена</b> (доступ открыт всем).\n\n"
                "Чтобы включить закрытый режим по подписке на канал:\n"
                "1. Добавь бота администратором в нужный канал.\n"
                "2. Отправь команду:\n"
                "<code>/setchannel -1001234567890 https://t.me/+ссылка_на_канал</code>\n"
                "<i>(ссылку можно не указывать — тогда неподписанным даже не будет видна кнопка канала)</i>",
                parse_mode="HTML",
            )
        return

    if raw.lower() in ("del", "off", "remove", "0", "выкл", "нет"):
        cat.set_required_channel(None, None)
        SUB_CACHE.clear()
        await message.answer("🔓 Проверка подписки на канал <b>выключена</b>. Кнопка «Смотреть» доступна всем.", parse_mode="HTML")
        return

    parts = raw.split(maxsplit=1)
    raw_id = parts[0].strip()
    ch_url = parts[1].strip() if len(parts) > 1 else None
    if re.fullmatch(r"-?\d+", raw_id):
        ch_id: int | str = int(raw_id)
    elif raw_id.startswith("@"):
        ch_id = raw_id
    else:
        await message.answer(
            "Укажите числовой ID канала (например <code>-1001234567890</code>) или <code>@username</code>.",
            parse_mode="HTML",
        )
        return

    warn_line = ""
    try:
        chat_obj = await bot.get_chat(ch_id)
        title_s = getattr(chat_obj, "title", None) or str(ch_id)
        warn_line = f"\nКанал найден: <b>{html.escape(title_s)}</b> ✅"
    except Exception as exc:
        warn_line = f"\n⚠️ Не удалось прочитать канал ({html.escape(str(exc))}). Убедись, что бот добавлен админом в этот канал!"

    cat.set_required_channel(ch_id, ch_url)
    SUB_CACHE.clear()
    await message.answer(
        f"🛡 <b>Проверка подписки на канал включена!</b>{warn_line}\n"
        f"• ID: <code>{html.escape(str(ch_id))}</code>\n"
        f"• Ссылка: {html.escape(ch_url or 'не указана')}\n\n"
        "Подписчики канала сразу видят кнопку «Смотреть», остальные — только белый каталог с трейлерами.",
        parse_mode="HTML",
    )


@router.message(Command("online"))
async def admin_online_cmd(message: Message) -> None:
    if not is_admin(message):
        return
    text, markup = cat.build_admin_online_view()
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


@router.message(Command("tracked"))
async def admin_tracked_cmd(message: Message) -> None:
    if not is_admin(message):
        return
    text, markup = cat.build_tracked_view(page=0, has_tmdb=bool(TMDB_API_KEY))
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


@router.message(Command("track"))
async def admin_track_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer(
            "Формат: <code>/track код [название для поиска]</code>\n"
            "Пример: <code>/track fallout Fallout</code>",
            parse_mode="HTML",
        )
        return
    parts = command.args.strip().split(maxsplit=1)
    code = parts[0].lower()
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await message.answer(f"Сериал или шоу <code>{html.escape(code)}</code> не найдены в каталоге.", parse_mode="HTML")
        return
    query = parts[1].strip() if len(parts) >= 2 else str(item.get("title") or code)
    wait_msg = await message.answer(f"🔎 Ищу «{html.escape(query)}» в TMDB и TVMaze...")
    async with aiohttp.ClientSession() as session:
        cands = await search_show_candidates(session, query, year=item.get("year"), limit=5)

    if not cands:
        await wait_msg.edit_text(
            f"Ничего не найдено по запросу «{html.escape(query)}».\n\n"
            f"• Попробуй английское/оригинальное название: <code>/track {code} Название</code>\n"
            f"• Или задай напоминание по дням недели: <code>/track_day {code} пт</code>",
            parse_mode="HTML",
        )
        return

    TRACK_CANDIDATES[code] = cands
    builder = InlineKeyboardBuilder()
    for c in cands:
        src_short = "m" if c["source"] == "tmdb" else "t"
        src_label = "TMDB" if c["source"] == "tmdb" else "TVMaze"
        yr = f" ({c['ext_year']})" if c.get("ext_year") else ""
        btn_txt = f"{src_label}: {c['ext_title']}{yr}"[:60]
        builder.row(
            InlineKeyboardButton(
                text=btn_txt,
                callback_data=f"tp:{code}:{src_short}:{c['ext_id']}",
            )
        )
    builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="trk:list:0"))
    await wait_msg.edit_text(
        f"Выбери совпадение для {cat.item_icon(item)} <b>{html.escape(cat.format_title(code, item))}</b> [<code>{code}</code>]:",
        reply_markup=builder.as_markup(),
        parse_mode="HTML",
    )


@router.message(Command("track_day"))
async def admin_track_day_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args or len(command.args.strip().split(maxsplit=1)) < 2:
        await message.answer(
            "Формат: <code>/track_day код дни_недели</code>\n"
            "Примеры:\n"
            "• <code>/track_day 3ostrova пт</code>\n"
            "• <code>/track_day serial1 вт, пт</code>",
            parse_mode="HTML",
        )
        return
    code, days_raw = command.args.strip().split(maxsplit=1)
    code = code.lower()
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await message.answer(f"Сериал или шоу <code>{html.escape(code)}</code> не найдены в каталоге.", parse_mode="HTML")
        return
    parsed = cat.parse_weekdays(days_raw)
    if not parsed:
        await message.answer("Не удалось распознать дни недели. Используйте: пн, вт, ср, чт, пт, сб, вс.")
        return
    cat.upsert_tracker(code, source="schedule", schedule_days=parsed, reset_notify=True)
    await message.answer(
        f"📅 Напоминание настроено!\n"
        f"{cat.item_icon(item)} <b>{html.escape(cat.format_title(code, item))}</b> [<code>{code}</code>]\n"
        f"Дни проверки: <b>{cat.format_weekdays(parsed)}</b> (с {TRACK_NOTIFY_HOUR_START:02d}:00).",
        parse_mode="HTML",
    )


@router.message(Command("track_check"))
async def admin_track_check_cmd(message: Message, bot: Bot) -> None:
    if not is_admin(message):
        return
    wait_msg = await message.answer("🔄 Проверяю выход новых серий по отслеживаемым сериалам...")
    checked, notified = await check_all_trackers(bot, force_notify=True)
    await wait_msg.edit_text(
        f"Готово! Проверено: <b>{checked}</b> · отправлено напоминаний: <b>{notified}</b>.",
        parse_mode="HTML",
    )


@router.message(Command("untrack"))
async def admin_untrack_cmd(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: <code>/untrack код</code>", parse_mode="HTML")
        return
    code = command.args.strip().lower()
    cat.set_tracker_status(code, "disabled", note="Отключено вручную")
    await message.answer(f"🔕 Отслеживание для <code>{html.escape(code)}</code> отключено.", parse_mode="HTML")


@router.message(Command("setmenu", "menuphoto"))
async def admin_set_menu_photo(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    arg = (command.args or "").strip().lower()
    if arg in ("del", "remove", "off", "нет"):
        cat.set_setting("menu_photo", None)
        await message.answer("Картинка главного меню удалена. Теперь меню снова текстовое.")
        return

    photo_id = extract_poster_id(message)
    if not photo_id:
        status = "установлена ✅" if cat.get_setting("menu_photo") else "не установлена"
        await message.answer(
            f"Картинка главного меню сейчас: <b>{status}</b>\n\n"
            "• Отправьте фото с подписью <code>/setmenu</code> или ответьте <code>/setmenu</code> на фото.\n"
            "• Чтобы убрать — отправьте <code>/setmenu del</code>.",
            parse_mode="HTML",
        )
        return

    cat.set_setting("menu_photo", photo_id)
    await message.answer("Картинка главного меню сохранена ✅ Нажмите /start, чтобы проверить!")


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
    if item_type == "show":
        cmd_name = "/addsh"
        example = "/addsh ostrova 10-15 | Три острова | 2026"
    elif item_type == "cartoons":
        cmd_name = "/addcs"
        example = "/addcs gravity 10-20 | Гравити Фолз | 2012"
    else:
        cmd_name = "/add"
        example = "/add fallout 10-17 | Фоллаут | 2024"
    if not command.args:
        await message.answer(
            f"Формат: {cmd_name} код [s2] ID_видео [| Название | год]\nМожно в подписи к фото-обложке!\nПример: {example}"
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
        season, ep_raw = str(int(rest[0][1:])), " ".join(rest[1:])
    else:
        season, ep_raw = "1", " ".join(rest)

    new_ids = cat.parse_episode_tokens(ep_raw)
    if not new_ids:
        await message.answer("Не удалось распознать ID. Пример: 10-14 или 18 19 20")
        return

    existing_before = cat.load_catalog().get(code)
    is_new = existing_before is None
    voice = cat.default_voice_for(existing_before)
    ok, added, total_s, err_or_voice = cat.add_episodes_to_catalog(
        code,
        voice,
        season,
        new_ids,
        title=title,
        year=year,
        poster=extract_poster_id(message),
        item_type=item_type,
    )
    if not ok:
        await message.answer(err_or_voice)
        return

    updated_item = cat.load_catalog()[code]
    link = build_direct_watch_link(await get_bot_username(bot), code)
    poster_line = "🖼 Обложка: установлена\n" if updated_item.get("poster") else ""
    notify_line = ""
    if added > 0:
        if is_new and cat.is_auto_release_notify_enabled() and not cat.is_release_notified(code):
            active_cnt = len(cat.get_active_user_ids())
            if active_cnt > 0:
                asyncio.create_task(notify_all_new_release(bot, code, message.chat.id))
                notify_line = f"\n📢 Рассылаю уведомление о новинке всем участникам ({active_cnt})..."
        else:
            subs = cat.get_series_subscribers(code)
            if subs:
                asyncio.create_task(notify_subscribers(bot, code, voice, season, added))
                notify_line = f"\n🔔 Отправляю уведомления подписчикам ({len(subs)})..."
        if cat.get_tracker(code):
            cat.update_tracker_check(code, note="Обновлён пользователем", clear_snooze=True)
        else:
            asyncio.create_task(auto_link_and_announce(bot, message.chat.id, code))

    await message.answer(
        f"Готово! {cat.item_icon(updated_item)} {cat.format_title(code, updated_item)} [{code}]\n"
        f"{poster_line}Озвучка: {voice} · Сезон: {season}\n"
        f"Добавлено {cat.ep_word(updated_item, 'gen_pl')}: {added} (в сезоне: {total_s})\nПостоянная ссылка:\n{link}{notify_line}"
    )


@router.message(Command("add"))
async def admin_add_series(message: Message, command: CommandObject, bot: Bot) -> None:
    await handle_add_episodic(message, command, bot, item_type="series")


@router.message(Command("addsh", "addshow"))
async def admin_add_show(message: Message, command: CommandObject, bot: Bot) -> None:
    await handle_add_episodic(message, command, bot, item_type="show")


@router.message(Command("addcs"))
async def admin_add_cartoon_series(message: Message, command: CommandObject, bot: Bot) -> None:
    await handle_add_episodic(message, command, bot, item_type="cartoons")


@router.message(Command("addv"))
async def admin_add_voice(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    if not command.args or command.args.count("|") < 3:
        await message.answer("Формат: /addv код | Озвучка | сезон | ID_серий\nПример: /addv fallout | LostFilm | 1 | 10-17")
        return
    parts = [p.strip() for p in command.args.split("|", maxsplit=3)]
    code, voice, season_raw, ep_raw = parts[0].lower(), parts[1], parts[2].lower().lstrip("s"), parts[3]
    if not cat.CODE_RE.match(code) or not voice or len(voice) > 32 or not season_raw.isdigit():
        await message.answer("Проверьте формат: код (латиница), озвучка (до 32 симв.), сезон (число).")
        return
    new_ids = cat.parse_episode_tokens(ep_raw)
    if not new_ids:
        await message.answer("Не удалось распознать ID.")
        return
    season = str(int(season_raw))
    ok, added, total_s, err = cat.add_episodes_to_catalog(
        code, voice, season, new_ids, poster=extract_poster_id(message), strict_type=False
    )
    if not ok:
        await message.answer(err)
        return
    notify_line = ""
    if added > 0:
        subs = cat.get_series_subscribers(code)
        if subs:
            asyncio.create_task(notify_subscribers(bot, code, voice, season, added))
            notify_line = f"\n🔔 Уведомляю подписчиков ({len(subs)})..."
        if cat.get_tracker(code):
            cat.update_tracker_check(code, note="Обновлён пользователем", clear_snooze=True)
    await message.answer(
        f"Готово! Код: {code}\nОзвучка: {voice} · Сезон: {season}\nДобавлено: {added} (в сезоне: {total_s})\n"
        f"Ссылка: {build_direct_watch_link(await get_bot_username(bot), code)}{notify_line}"
    )


@router.message(Command("addm"))
async def admin_add_movie(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: /addm код ID | Название | год(необяз.)\nПример: /addm matrix 15 | Матрица | 1999")
        return
    parts = [p.strip() for p in command.args.split("|")]
    head = parts[0].split()
    if len(head) != 2 or not head[1].isdigit():
        await message.answer("Укажите код и числовой ID сообщения. Пример: /addm matrix 15 | Матрица | 1999")
        return
    code, msg_id = head[0].lower(), int(head[1])
    if not cat.CODE_RE.match(code):
        await message.answer("Код: 1–32 символа (латиница, цифры, _ и -).")
        return
    title = parts[1] if len(parts) >= 2 and parts[1] else code
    year = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else None
    catalog_data = cat.load_catalog()
    existing = catalog_data.get(code)
    if existing and (cat.is_episodic(existing) or existing.get("type") == "cartoons"):
        await message.answer("Этот код уже занят сериалом, шоу или мультфильмом.")
        return
    is_new = existing is None
    poster = extract_poster_id(message) or (existing.get("poster") if existing else None)
    trailer = existing.get("trailer") if existing else None
    genres = existing.get("genres") if existing else []
    rating = existing.get("rating") if existing else None
    catalog_data[code] = {"type": "movie", "title": title, "year": year, "msg_id": msg_id, "poster": poster, "trailer": trailer, "genres": genres, "rating": rating}
    cat.save_catalog(catalog_data)
    poster_line = "🖼 Обложка: установлена\n" if poster else ""
    notify_line = ""
    if is_new and cat.is_auto_release_notify_enabled() and not cat.is_release_notified(code):
        active_cnt = len(cat.get_active_user_ids())
        if active_cnt > 0:
            asyncio.create_task(notify_all_new_release(bot, code, message.chat.id))
            notify_line = f"\n📢 Рассылаю уведомление о новинке всем участникам ({active_cnt})..."
    await message.answer(
        f"Фильм сохранён!\n🎬 {cat.format_title(code, catalog_data[code])} (ID: {msg_id})\n"
        f"{poster_line}Ссылка: {build_direct_watch_link(await get_bot_username(bot), code)}{notify_line}"
    )


@router.message(Command("addc", "addcartoon"))
async def admin_add_cartoon(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer(
            "Формат для полнометражного мультфильма:\n"
            "/addc код ID | Название | год(необяз.)\n"
            "Пример: /addc cat2026 45 | Кот в шляпе | 2026\n\n"
            "Для мультсериала с сериями используйте /addcs (или укажите диапазон, например 10-14)."
        )
        return
    parts = [p.strip() for p in command.args.split("|")]
    head = parts[0].split()
    if len(head) < 2:
        await message.answer("Укажите код и ID сообщения. Пример: /addc cat2026 45 | Кот в шляпе | 2026")
        return
    code = head[0].lower()
    if not cat.CODE_RE.match(code):
        await message.answer("Код: 1–32 символа (латиница, цифры, _ и -).")
        return

    existing = cat.load_catalog().get(code)
    looks_episodic = (
        len(head) > 2
        or "-" in head[1]
        or "_" in head[1]
        or "," in head[1]
        or bool(re.fullmatch(r"s\d+", head[1].lower()))
        or (existing is not None and existing.get("type") == "cartoons" and cat.is_episodic(existing))
    )
    if looks_episodic:
        await handle_add_episodic(message, command, bot, item_type="cartoons")
        return

    if not head[1].isdigit():
        await message.answer("Укажите числовой ID сообщения (или диапазон для мультсериала). Пример: /addc cat2026 45 | Кот в шляпе | 2026")
        return
    msg_id = int(head[1])
    title = parts[1] if len(parts) >= 2 and parts[1] else code
    year = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else None
    catalog_data = cat.load_catalog()
    existing = catalog_data.get(code)
    if existing and existing.get("type") != "cartoons":
        await message.answer("Этот код уже занят фильмом, сериалом или шоу.")
        return
    is_new = existing is None
    poster = extract_poster_id(message) or (existing.get("poster") if existing else None)
    trailer = existing.get("trailer") if existing else None
    genres = existing.get("genres") if existing else []
    rating = existing.get("rating") if existing else None
    catalog_data[code] = {"type": "cartoons", "title": title, "year": year, "msg_id": msg_id, "poster": poster, "trailer": trailer, "genres": genres, "rating": rating}
    cat.save_catalog(catalog_data)
    poster_line = "🖼 Обложка: установлена\n" if poster else ""
    notify_line = ""
    if is_new and cat.is_auto_release_notify_enabled() and not cat.is_release_notified(code):
        active_cnt = len(cat.get_active_user_ids())
        if active_cnt > 0:
            asyncio.create_task(notify_all_new_release(bot, code, message.chat.id))
            notify_line = f"\n📢 Рассылаю уведомление о новинке всем участникам ({active_cnt})..."
    await message.answer(
        f"Мультфильм сохранён!\n🧸 {cat.format_title(code, catalog_data[code])} (ID: {msg_id})\n"
        f"{poster_line}Ссылка: {build_direct_watch_link(await get_bot_username(bot), code)}{notify_line}"
    )


@router.message(Command("announce"))
async def admin_announce_release(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: <code>/announce код</code> — разослать всем уведомление о фильме/сериале/мультфильме.", parse_mode="HTML")
        return
    code = command.args.strip().lower()
    item = cat.load_catalog().get(code)
    if not item:
        await message.answer(f"Запись «{html.escape(code)}» не найдена в каталоге.")
        return
    active_cnt = len(cat.get_active_user_ids())
    if active_cnt == 0:
        await message.answer("В базе пока нет активных пользователей.")
        return
    asyncio.create_task(notify_all_new_release(bot, code, message.chat.id, force=True))
    await message.answer(
        f"📢 Запустил рассылку уведомления о {cat.item_icon(item)} <b>{html.escape(cat.format_title(code, item))}</b> ({active_cnt} чел.).",
        parse_mode="HTML",
    )


@router.message(Command("autonotify"))
async def admin_autonotify_toggle(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    arg = (command.args or "").strip().lower()
    if arg in ("on", "1", "вкл", "да"):
        cat.set_setting("auto_release_notify", "1")
        await message.answer("🔔 Автоматические уведомления о новых фильмах и сериалах <b>включены</b> ✅", parse_mode="HTML")
    elif arg in ("off", "0", "выкл", "нет"):
        cat.set_setting("auto_release_notify", "0")
        await message.answer("🔕 Автоматические уведомления о новинках <b>выключены</b>. Можно рассылать вручную через <code>/announce код</code>.", parse_mode="HTML")
    else:
        status = "включены ✅" if cat.is_auto_release_notify_enabled() else "выключены 🔕"
        await message.answer(
            f"Автоуведомления о новинках сейчас: <b>{status}</b>\n\n"
            "• <code>/autonotify on</code> — включить\n"
            "• <code>/autonotify off</code> — выключить\n"
            "• <code>/announce код</code> — разослать уведомление вручную",
            parse_mode="HTML",
        )


@router.message(Command("poster"))
async def admin_set_poster(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Отправьте фото с подписью /poster код, ответьте /poster код на фото или напишите /poster код del")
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


@router.message(Command("trailer"))
async def admin_set_trailer(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args or len(command.args.strip().split(maxsplit=1)) < 2:
        await message.answer(
            "Формат:\n"
            "• <code>/trailer код YouTube_ссылка</code> — сохранить трейлер\n"
            "• <code>/trailer код del</code> — удалить трейлер\n\n"
            "Пример: <code>/trailer spiderman2026 https://youtu.be/dQw4w9WgXcQ</code>",
            parse_mode="HTML",
        )
        return
    code, raw_val = command.args.strip().split(maxsplit=1)
    code = code.lower()
    catalog_data = cat.load_catalog()
    if code not in catalog_data:
        await message.answer(f"Запись «{html.escape(code)}» не найдена.")
        return
    if raw_val.strip().lower() in ("del", "remove", "off", "нет"):
        cat.set_item_trailer(code, None)
        await message.answer(f"🗑 Трейлер для <code>{html.escape(code)}</code> удалён.", parse_mode="HTML")
        return
    ok, norm_url, yt_id = cat.set_item_trailer(code, raw_val)
    if not ok or not norm_url:
        await message.answer("Не удалось распознать ссылку на YouTube. Примеры: https://youtu.be/... или https://www.youtube.com/watch?v=...")
        return
    await message.answer(
        f"🎬 Трейлер сохранён для {cat.format_title(code, catalog_data[code])} [<code>{html.escape(code)}</code>] ✅\n"
        f"ID: <code>{yt_id}</code>\n{norm_url}",
        parse_mode="HTML",
    )


@router.message(Command("genres", "genre"))
async def admin_set_genres(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args or len(command.args.strip().split(maxsplit=1)) < 2:
        await message.answer(
            "Формат:\n"
            "• <code>/genres код Боевик, Фантастика, Приключения</code>\n"
            "• <code>/genres код del</code> — очистить жанры",
            parse_mode="HTML",
        )
        return
    code, raw_val = command.args.strip().split(maxsplit=1)
    code = code.lower()
    catalog_data = cat.load_catalog()
    if code not in catalog_data:
        await message.answer(f"Запись «{html.escape(code)}» не найдена.")
        return
    if raw_val.strip().lower() in ("del", "remove", "off", "нет"):
        cat.set_item_meta(code, genres=[])
        await message.answer(f"🗑 Жанры для <code>{html.escape(code)}</code> очищены.", parse_mode="HTML")
        return
    ok, genres_clean, _ = cat.set_item_meta(code, genres=raw_val)
    if not ok or not genres_clean:
        await message.answer("Не удалось распознать жанры. Укажите через запятую, например: Боевик, Комедия")
        return
    await message.answer(
        f"🏷 Жанры сохранены для {html.escape(cat.format_title(code, catalog_data[code]))} [<code>{html.escape(code)}</code>] ✅\n"
        f"{html.escape(', '.join(genres_clean))}",
        parse_mode="HTML",
    )


@router.message(Command("rating", "rate"))
async def admin_set_rating(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args or len(command.args.strip().split(maxsplit=1)) < 2:
        await message.answer(
            "Формат:\n"
            "• <code>/rating код 8.4</code> — рейтинг от 0 до 10\n"
            "• <code>/rating код del</code> — удалить рейтинг",
            parse_mode="HTML",
        )
        return
    code, raw_val = command.args.strip().split(maxsplit=1)
    code = code.lower()
    catalog_data = cat.load_catalog()
    if code not in catalog_data:
        await message.answer(f"Запись «{html.escape(code)}» не найдена.")
        return
    if raw_val.strip().lower() in ("del", "remove", "off", "нет"):
        cat.set_item_meta(code, rating=None)
        await message.answer(f"🗑 Рейтинг для <code>{html.escape(code)}</code> удалён.", parse_mode="HTML")
        return
    parsed = cat.normalize_rating(raw_val)
    if parsed is None:
        await message.answer("Рейтинг должен быть числом от 0 до 10 (например: <code>8.4</code>).", parse_mode="HTML")
        return
    cat.set_item_meta(code, rating=parsed)
    await message.answer(
        f"⭐ Рейтинг <b>{parsed:.1f}</b> сохранён для {html.escape(cat.format_title(code, catalog_data[code]))} [<code>{html.escape(code)}</code>] ✅",
        parse_mode="HTML",
    )


@router.message(Command("meta"))
async def admin_set_meta(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args or len(command.args.strip().split(maxsplit=1)) < 2:
        await message.answer(
            "Формат:\n"
            "• <code>/meta код 8.4 | Боевик, Фантастика</code>\n"
            "• <code>/meta код del</code> — очистить рейтинг и жанры",
            parse_mode="HTML",
        )
        return
    code, rest = command.args.strip().split(maxsplit=1)
    code = code.lower()
    catalog_data = cat.load_catalog()
    if code not in catalog_data:
        await message.answer(f"Запись «{html.escape(code)}» не найдена.")
        return
    if rest.strip().lower() in ("del", "remove", "off", "нет"):
        cat.set_item_meta(code, genres=[], rating=None)
        await message.answer(f"🗑 Рейтинг и жанры для <code>{html.escape(code)}</code> очищены.", parse_mode="HTML")
        return
    parts = [p.strip() for p in rest.split("|", maxsplit=1)]
    r_val = parts[0]
    g_val = parts[1] if len(parts) > 1 else ""
    parsed_r = None
    if r_val and r_val not in ("-", "нет"):
        parsed_r = cat.normalize_rating(r_val)
        if parsed_r is None:
            await message.answer("Первый параметр должен быть рейтингом от 0 до 10 (или «-», чтобы пропустить).")
            return
    ok, genres_clean, rating_clean = cat.set_item_meta(
        code,
        genres=g_val if len(parts) > 1 else ...,
        rating=parsed_r if r_val else ...,
    )
    if not ok:
        await message.answer("Не удалось сохранить данные.")
        return
    r_str = f"{rating_clean:.1f}" if rating_clean is not None else "—"
    g_str = ", ".join(genres_clean) if genres_clean else "—"
    await message.answer(
        f"✅ Обновлено для {html.escape(cat.format_title(code, catalog_data[code]))} [<code>{html.escape(code)}</code>]\n"
        f"⭐ Рейтинг: <b>{r_str}</b>\n🏷 Жанры: {html.escape(g_str)}",
        parse_mode="HTML",
    )


@router.message(Command("title"))
async def admin_set_title(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args or len(command.args.strip().split(maxsplit=1)) < 2:
        await message.answer("Формат: /title код Название | год(необяз.)")
        return
    code, rest = command.args.strip().split(maxsplit=1)
    code = code.lower()
    meta = [p.strip() for p in rest.split("|")]
    catalog_data = cat.load_catalog()
    if code not in catalog_data:
        await message.answer(f"Запись «{code}» не найдена.")
        return
    catalog_data[code]["title"] = meta[0]
    if len(meta) >= 2:
        catalog_data[code]["year"] = int(meta[1]) if meta[1].isdigit() else None
    cat.save_catalog(catalog_data)
    extra = f"\n<i>Если нужно обновить привязку трекера —</i> <code>/track {code}</code>" if cat.is_episodic(catalog_data[code]) else ""
    await message.answer(f"Обновлено: {cat.format_title(code, catalog_data[code])} [{code}]{extra}", parse_mode="HTML")


@router.message(Command("fwd", "fwdsh", "fwdc"))
async def admin_start_fwd(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    cmd_low = (command.command or "").lower()
    if not command.args:
        await message.answer(f"Формат: /{command.command} код [s2] [| Озвучка]")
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
    season = str(int(tokens[1][1:])) if len(tokens) >= 2 and re.fullmatch(r"s\d+", tokens[1].lower()) else "1"
    existing = cat.load_catalog().get(code)
    if existing and cat.is_single_video(existing):
        await message.answer("Этот код уже занят полнометражным фильмом или мультфильмом.")
        return
    default_type = "show" if cmd_low == "fwdsh" else ("cartoons" if cmd_low == "fwdc" else "series")
    item_type = existing["type"] if existing else default_type
    voice = voice_override or cat.default_voice_for(existing)
    ADMIN_FORWARD_STATE[message.from_user.id] = {
        "code": code,
        "voice": voice,
        "season": season,
        "item_type": item_type,
        "is_new": existing is None,
        "added_ids": [],
    }
    kind_gen = "шоу" if item_type == "show" else ("мультсериала" if item_type == "cartoons" else "сериала")
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Готово (завершить)", callback_data="fwd_done")
    await message.answer(
        f"Режим пересылки включён для {kind_gen} <b>{html.escape(code)}</b>\n"
        f"Озвучка: {html.escape(voice)} · Сезон: {html.escape(season)}\n\n"
        "Пересылайте сюда сообщения с видео из канала-базы. Когда закончите — нажмите кнопку ниже или /done.",
        reply_markup=builder.as_markup(),
        parse_mode="HTML",
    )


async def finish_forward_mode(bot: Bot, chat_id: int, admin_id: int) -> None:
    state = ADMIN_FORWARD_STATE.pop(admin_id, None)
    if not state:
        await bot.send_message(chat_id=chat_id, text="Режим пересылки сейчас не активен.")
        return
    code, added_count = state["code"], len(state["added_ids"])
    link = build_direct_watch_link(await get_bot_username(bot), code)
    text = f"Режим пересылки завершён.\nКод: {code} ({state['voice']}, Сезон {state['season']})\nДобавлено видео: {added_count}\nСсылка: {link}"

    if added_count > 0:
        if cat.get_tracker(code):
            cat.update_tracker_check(code, note="Обновлён пользователем", clear_snooze=True)
        else:
            asyncio.create_task(auto_link_and_announce(bot, chat_id, code))

        if state.get("is_new") and cat.is_auto_release_notify_enabled() and not cat.is_release_notified(code):
            active_cnt = len(cat.get_active_user_ids())
            if active_cnt > 0:
                asyncio.create_task(notify_all_new_release(bot, code, chat_id))
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"{text}\n📢 Рассылаю уведомление о новинке всем участникам ({active_cnt})...",
                )
                return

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


async def start_forward_from_webapp(
    bot: Bot, admin_id: int, code: str, voice: str, season: str
) -> None:
    item = cat.load_catalog().get(code)
    if not item or not cat.is_episodic(item):
        raise ValueError("Item is not episodic")
    item_type = item["type"]
    ADMIN_FORWARD_STATE[admin_id] = {
        "code": code,
        "voice": voice,
        "season": season,
        "item_type": item_type,
        "is_new": False,
        "added_ids": [],
    }
    kind_gen = "шоу" if item_type == "show" else ("мультсериала" if item_type == "cartoons" else "сериала")
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Готово (завершить)", callback_data="fwd_done")
    await bot.send_message(
        chat_id=admin_id,
        text=(
            f"📨 Режим пересылки включён из приложения для {kind_gen} <b>{html.escape(cat.format_title(code, item))}</b> [<code>{html.escape(code)}</code>]\n"
            f"Озвучка: {html.escape(voice)} · Сезон: {html.escape(season)}\n\n"
            "Пересылайте сюда сообщения с видео из канала-базы. Когда закончите — нажмите кнопку ниже или /done."
        ),
        reply_markup=builder.as_markup(),
        parse_mode="HTML",
    )


@router.message(Command("done"))
async def admin_done_cmd(message: Message, bot: Bot) -> None:
    if is_admin(message):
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
    link = build_direct_watch_link(username, code)
    extra_links = (
        f"\nКарточка в приложении: {build_app_card_link(username, code)}"
        f"\nЗапасная ссылка (/start): https://t.me/{username}?start={code}"
        if WEBAPP_URL
        else ""
    )
    poster_status = "есть ✅" if item.get("poster") else "нет"
    trailer_status = "есть ✅" if cat.extract_youtube_id(item.get("trailer")) else "нет"
    rating_str = f"⭐ {item['rating']:.1f}" if item.get("rating") is not None else "нет"
    genres_str = ", ".join(item.get("genres") or []) or "нет"
    likes, dislikes = cat.get_rating_counts(code)
    rev_cnt = cat.count_approved_reviews(code)
    if cat.is_single_video(item):
        await message.answer(
            f"{cat.item_icon(item)} {cat.format_title(code, item)} [код: {code}]\nРейтинг: {rating_str} | Жанры: {genres_str}\nОбложка: {poster_status} | Трейлер: {trailer_status} | Оценки: 👍 {likes} / 👎 {dislikes} | Отзывы: {rev_cnt}\nID в базе: {item['msg_id']}\nСсылка: {link}{extra_links}"
        )
        return
    tr = cat.get_tracker(code)
    if not tr:
        trk_line = "не настроен"
    elif tr["source"] in ("tmdb", "tvmaze"):
        trk_line = f"{tr['source'].upper()} — {tr['ext_title'] or tr['ext_id']}"
    elif tr["source"] == "schedule":
        trk_line = f"расписание ({cat.format_weekdays(tr['schedule_days'])})"
    elif tr["source"] == "disabled":
        trk_line = "отключён"
    else:
        trk_line = "не найден онлайн"

    short = cat.ep_word(item, "short")
    lines = [
        f"{cat.item_icon(item)} {cat.format_title(code, item)} [код: {code}]",
        f"Рейтинг: {rating_str} | Жанры: {genres_str}",
        f"Обложка: {poster_status} | Трейлер: {trailer_status} | Оценки: 👍 {likes} / 👎 {dislikes} | Отзывы: {rev_cnt}",
        f"Трекер серий: {trk_line}",
        f"Ссылка: {link}{extra_links}",
        f"Подписчиков на обновления: {len(cat.get_series_subscribers(code))}",
    ]
    for vname, seasons in item.get("voices", {}).items():
        lines.append(f"\n🎙 Озвучка: {vname}")
        for sname in cat.sorted_season_keys(seasons):
            eps = seasons[sname]
            lines.append(
                f"  • Сезон {sname} ({len(eps)} {short}): "
                + ", ".join(f"{i}→{mid}" for i, mid in enumerate(eps, start=1))
            )
    await send_long_message(message, lines)


@router.message(Command("list"))
async def admin_list_series(message: Message, bot: Bot) -> None:
    if not is_admin(message):
        return
    catalog_data = cat.load_catalog()
    if not catalog_data:
        await message.answer("База пока пуста. Добавьте сериал (/add), шоу (/addsh), мультфильм (/addc, /addcs) или фильм (/addm).")
        return
    username = await get_bot_username(bot)
    lines = ["Каталог бота:"]
    for code, item in catalog_data.items():
        link = build_direct_watch_link(username, code)
        p_icon = " 🖼" if item.get("poster") else ""
        if cat.is_single_video(item):
            lines.append(f"{cat.item_icon(item)} {cat.format_title(code, item)}{p_icon} [{code}] (ID {item['msg_id']}) — {link}")
        else:
            v_cnt = len(item.get("voices", {}))
            v_info = f", озв.: {v_cnt}" if v_cnt > 1 else ""
            lines.append(
                f"{cat.item_icon(item)} {cat.format_title(code, item)}{p_icon} [{code}] ({cat.count_series_episodes(item)} {cat.ep_word(item, 'short')}{v_info}) — {link}"
            )
    await send_long_message(message, lines)


@router.message(Command("del_ep"))
async def admin_del_episode(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: /del_ep код [s2] номер или /del_ep код | Озвучка | сезон | номер")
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
    now, today_ts = time.time(), cat.get_today_start_ts()
    total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    active_users = conn.execute("SELECT COUNT(*) FROM users WHERE is_blocked = 0").fetchone()[0]
    vip_users = cat.get_vip_count()
    viewers_today = conn.execute("SELECT COUNT(DISTINCT user_id) FROM views WHERE viewed_at >= ?", (today_ts,)).fetchone()[0]
    views_today = conn.execute("SELECT COUNT(*) FROM views WHERE viewed_at >= ?", (today_ts,)).fetchone()[0]
    views_24h = conn.execute("SELECT COUNT(*) FROM views WHERE viewed_at >= ?", (now - 86400,)).fetchone()[0]
    views_7d = conn.execute("SELECT COUNT(*) FROM views WHERE viewed_at >= ?", (now - 7 * 86400,)).fetchone()[0]
    views_all = conn.execute("SELECT COUNT(*) FROM views").fetchone()[0]
    pending_dels = conn.execute("SELECT COUNT(*) FROM delete_queue").fetchone()[0]
    total_subs = conn.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0]
    total_favs = conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
    total_votes = conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0]
    total_achs = conn.execute("SELECT COUNT(*) FROM achievements").fetchone()[0]
    top_rows = conn.execute("SELECT code, COUNT(*) AS cnt FROM views GROUP BY code ORDER BY cnt DESC LIMIT 10").fetchall()
    catalog_data = cat.load_catalog()

    lines = [
        "📊 Статистика бота:",
        f"• Пользователей всего: {total_users} (активных: {active_users}, VIP: {vip_users}, заблокировали: {total_users - active_users})",
        f"• Проверка подписки на канал: {f'вкл 🛡 ({get_active_channel()[0]})' if get_active_channel()[0] else 'выкл 🔓'}",
        f"• Сегодня смотрели: {viewers_today} чел. ({views_today} просм.)",
        f"• Просмотров: {views_24h} за 24 ч. | {views_7d} за 7 дн. | {views_all} всего",
        f"• Подписок: {total_subs} | Избранное: {total_favs} | Оценок: {total_votes} | Ачивок: {total_achs}",
        f"• Видео ждут автоудаления: {pending_dels} | Записей в каталоге: {len(catalog_data)}",
    ]
    if top_rows:
        lines.append("\n🔥 Топ-10 популярных:")
        for i, (code, cnt) in enumerate(top_rows, start=1):
            label = cat.format_title(code, catalog_data[code]) if code in catalog_data else code
            lines.append(f"{i}. {label} — {cnt} просм.")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🟢 Онлайн и подписчики", callback_data="adm:online")],
            [InlineKeyboardButton(text="👀 Кто и что смотрел сегодня", callback_data="adm:today:users:0")],
            [InlineKeyboardButton(text="📡 Отслеживание новых серий", callback_data="trk:list:0")],
        ]
    )
    await message.answer("\n".join(lines), reply_markup=kb)


@router.message(Command("broadcast"))
async def admin_broadcast(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if BROADCAST_RUNNING:
        await message.answer("Предыдущая рассылка ещё идёт.")
        return
    user_count = len(cat.get_active_user_ids())
    if user_count == 0:
        await message.answer("В базе пока нет активных пользователей.")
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
        await message.answer("Используйте /broadcast Текст или ответьте /broadcast на готовый пост.")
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
            tmp_db.unlink(missing_ok=True)
    if not sent_any:
        await message.answer("Файлы базы пока не созданы.")


@router.message(
    F.from_user.id.in_(ADMIN_IDS),
    lambda m: m.from_user is not None and m.from_user.id in ADMIN_FORWARD_STATE,
)
async def admin_forward_receiver(message: Message) -> None:
    state = ADMIN_FORWARD_STATE[message.from_user.id]
    fwd = extract_forwarded_channel_msg(message)
    if not fwd:
        await message.answer("Перешлите именно сообщение из канала-базы. Чтобы закончить — /done.")
        return
    fwd_chat_id, fwd_msg_id = fwd
    if fwd_chat_id != STORAGE_CHANNEL_ID:
        await message.answer(f"Сообщение не из канала-базы! ID: {fwd_chat_id}, ожидается: {STORAGE_CHANNEL_ID}")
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
            f"➕ Добавлено: {label} #{total_s} (ID {fwd_msg_id}) → {state['code']} [{state['voice']}, Сезон {state['season']}]"
        )
    else:
        await message.answer(f"ℹ️ ID {fwd_msg_id} уже есть в этом сезоне, пропущено.")


# ===================== CALLBACK-ОБРАБОТЧИКИ ТРЕКЕРА И АДМИНКИ =====================

@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data == "m:home")
async def cb_menu_home(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    if isinstance(callback.message, Message):
        chat_id = callback.message.chat.id
        await clear_old_messages(bot, chat_id)
        await send_main_menu(bot, chat_id, callback.from_user.id, callback.from_user.full_name)
    await callback.answer()


@router.callback_query(F.data == "adm:online")
async def cb_admin_online(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    text, markup = cat.build_admin_online_view()
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer("Обновлено")


@router.callback_query(F.data.startswith("trk:list:"))
async def cb_trk_list(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    raw_pg = (callback.data or "").split(":", maxsplit=2)[2]
    page = int(raw_pg) if raw_pg.isdigit() else 0
    text, markup = cat.build_tracked_view(page=page, has_tmdb=bool(TMDB_API_KEY))
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data == "trk:check")
async def cb_trk_check(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    await callback.answer("Проверяю выходы новых серий...")
    checked, notified = await check_all_trackers(bot, force_notify=True)
    await callback.message.answer(
        f"🔄 Проверка завершена.\nПроверено: <b>{checked}</b> · отправлено напоминаний: <b>{notified}</b>.",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "trk:auto")
async def cb_trk_auto(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    await callback.answer("Запускаю автопоиск...")
    catalog_data = cat.load_catalog()
    trackers = cat.get_all_trackers()
    found = not_found = 0
    async with aiohttp.ClientSession() as session:
        for code, item in catalog_data.items():
            if not cat.is_episodic(item):
                continue
            tr = trackers.get(code)
            if tr and tr["source"] in ("tmdb", "tvmaze", "schedule", "disabled"):
                continue
            matched = await auto_match_item(session, code, item)
            if matched:
                found += 1
            else:
                not_found += 1
            await asyncio.sleep(0.25)

    text, markup = cat.build_tracked_view(page=0, has_tmdb=bool(TMDB_API_KEY))
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.message.answer(
        f"🤖 Автопоиск завершён.\nНайдено и привязано: <b>{found}</b> · не найдено: <b>{not_found}</b>.",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("tp:"))
async def cb_trk_pick(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 4:
        await callback.answer()
        return
    _, code, src_short, ext_id = parts
    source = "tmdb" if src_short == "m" else "tvmaze"
    chosen = next(
        (c for c in TRACK_CANDIDATES.get(code, []) if c["source"] == source and str(c["ext_id"]) == ext_id),
        None,
    )
    ext_title = chosen["ext_title"] if chosen else ext_id
    ext_year = chosen.get("ext_year") if chosen else None
    cat.upsert_tracker(
        code, source=source, ext_id=ext_id, ext_title=ext_title, ext_year=ext_year, reset_notify=True
    )
    TRACK_CANDIDATES.pop(code, None)
    yr = f" ({ext_year})" if ext_year else ""
    src_label = "TMDB" if source == "tmdb" else "TVMaze"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Проверить прямо сейчас", callback_data="trk:check")],
            [InlineKeyboardButton(text="📡 Все отслеживаемые", callback_data="trk:list:0")],
        ]
    )
    try:
        await callback.message.edit_text(
            f"✅ <b>Привязано!</b>\n"
            f"Код: <code>{html.escape(code)}</code> → <b>{html.escape(ext_title)}{yr}</b> ({src_label})",
            reply_markup=kb,
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
    await callback.answer("Привязано!")


@router.callback_query(F.data.startswith("trk_snz:"))
async def cb_trk_snooze(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    code = (callback.data or "").split(":", maxsplit=1)[1]
    cat.snooze_tracker(code, hours=24)
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text or callback.message.text or ''}\n\n<i>⏳ Напомню снова через 24 часа</i>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
    await callback.answer("Отложено на завтра ⏳")


@router.callback_query(F.data.startswith("trk_ok:"))
async def cb_trk_ok(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    code = (callback.data or "").split(":", maxsplit=1)[1]
    cat.update_tracker_check(code, clear_snooze=True)
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text or callback.message.text or ''}\n\n<b>✅ Принято — напомню о следующей серии</b>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
    await callback.answer("Ок, учтено!")


@router.callback_query(F.data.startswith("trk_off:"))
async def cb_trk_off(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    code = (callback.data or "").split(":", maxsplit=1)[1]
    cat.set_tracker_status(code, "disabled", note="Отключено кнопкой")
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text or callback.message.text or ''}\n\n<i>🔕 Слежка отключена</i>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
    await callback.answer("Отслеживание отключено 🔕")


@router.callback_query(F.data.startswith("adm:today:"))
async def cb_admin_today(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 4 or not parts[3].isdigit():
        await callback.answer()
        return
    text, markup = cat.build_admin_today_view(
        mode=parts[2] if parts[2] in ("users", "log") else "users", page=int(parts[3])
    )
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data == "fwd_done")
async def cb_fwd_done(callback: CallbackQuery, bot: Bot) -> None:
    if isinstance(callback.message, Message) and callback.from_user.id in ADMIN_IDS:
        await callback.answer()
        await finish_forward_mode(bot, callback.message.chat.id, callback.from_user.id)
    else:
        await callback.answer()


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
    if isinstance(callback.message, Message) and callback.from_user.id in ADMIN_IDS:
        PENDING_NOTIFY.pop(callback.from_user.id, None)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
    await callback.answer("Без уведомления.")


@router.callback_query(F.data == "bc_cancel")
async def cb_bc_cancel(callback: CallbackQuery) -> None:
    if isinstance(callback.message, Message) and callback.from_user.id in ADMIN_IDS:
        PENDING_BROADCAST.pop(callback.from_user.id, None)
        await callback.message.edit_text("Рассылка отменена.")
    await callback.answer("Отменено.")


@router.callback_query(F.data == "bc_go")
async def cb_bc_go(callback: CallbackQuery, bot: Bot) -> None:
    global BROADCAST_RUNNING
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    draft = PENDING_BROADCAST.pop(callback.from_user.id, None)
    if not draft or BROADCAST_RUNNING:
        await callback.answer("Недоступно.", show_alert=True)
        return
    BROADCAST_RUNNING = True
    await callback.answer("Запущено!")
    await callback.message.edit_text("📣 Рассылка запущена. Отчёт придёт после завершения.")
    asyncio.create_task(run_broadcast(bot, callback.message.chat.id, draft))


# ===================== CALLBACK-ОБРАБОТЧИКИ ПРОСМОТРА =====================

@router.callback_query(F.data == "chk_sub")
async def cb_check_sub(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message):
        return
    user_id = callback.from_user.id
    cat.upsert_user(callback.from_user)
    if not check_cooldown(user_id, 0.8):
        await callback.answer("Подождите секунду ⏳")
        return
    if not await is_subscribed(bot, user_id, force=True):
        await callback.answer("Подписка не найдена. Подпишитесь и нажмите ещё раз.", show_alert=True)
        return
    await callback.answer("Подписка подтверждена! ✅")
    chat_id = callback.message.chat.id
    saved_arg = cat.pop_pending_start(user_id)
    await clear_old_messages(bot, chat_id)
    if saved_arg:
        await process_start_arg(bot, chat_id, user_id, saved_arg)
    else:
        await send_main_menu(bot, chat_id, user_id, callback.from_user.full_name)


@router.callback_query(F.data.startswith("open:"))
async def cb_open_item(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id, chat_id = callback.from_user.id, callback.message.chat.id
    cat.upsert_user(callback.from_user)
    code = callback.data.split(":", maxsplit=1)[1]
    item = cat.load_catalog().get(code)
    if not item:
        await callback.answer("Запись не найдена или удалена.", show_alert=True)
        return
    if not check_cooldown(user_id, VIDEO_COOLDOWN_SECONDS if cat.is_single_video(item) else NAV_COOLDOWN_SECONDS):
        await callback.answer("Не так быстро ⏳")
        return
    if not await is_subscribed(bot, user_id):
        await callback.answer("Доступно подписчикам канала.", show_alert=True)
        return
    await callback.answer()
    await clear_old_messages(bot, chat_id)
    if cat.is_single_video(item):
        await send_movie_video(
            bot, chat_id, user_id, item["msg_id"], code, cat.format_title(code, item), item.get("poster")
        )
    else:
        await send_series_entry(bot, chat_id, user_id, code)


@router.callback_query(F.data.startswith("vv:"))
async def cb_back_voices(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data or not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    code = callback.data.split(":", maxsplit=1)[1]
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item):
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    active_menus.pop(callback.message.chat.id, None)
    text, markup = cat.build_voices_view(
        callback.from_user.id, code, item, webapp_url=WEBAPP_URL or None
    )
    await edit_card_message(callback, bot, text, markup, keep_photo=True)
    await callback.answer()


@router.callback_query(F.data.startswith("v:"))
async def cb_select_voice(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data or not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    code, vi = parts[1], int(parts[2])
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item) or vi >= len(item.get("voices", {})):
        await callback.answer("Данные обновились, откройте заново.", show_alert=True)
        return
    voices = list(item["voices"].keys())
    if len(cat.sorted_season_keys(item["voices"][voices[vi]])) > 1:
        active_menus.pop(callback.message.chat.id, None)
        text, markup = cat.build_seasons_view(
            callback.from_user.id, code, item, vi, webapp_url=WEBAPP_URL or None
        )
    else:
        text, markup = cat.build_episodes_view(
            callback.from_user.id, code, item, vi, 0, 0, format_timer_text(), webapp_url=WEBAPP_URL or None
        )
        active_menus[callback.message.chat.id] = (callback.message.message_id, code, vi, 0)
    await edit_card_message(callback, bot, text, markup, keep_photo=True)
    await callback.answer()


@router.callback_query(F.data.startswith("vs:"))
async def cb_back_seasons(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data or not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    item = cat.load_catalog().get(parts[1])
    if not cat.is_episodic(item):
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    active_menus.pop(callback.message.chat.id, None)
    text, markup = cat.build_seasons_view(
        callback.from_user.id, parts[1], item, int(parts[2]), webapp_url=WEBAPP_URL or None
    )
    await edit_card_message(callback, bot, text, markup, keep_photo=True)
    await callback.answer()


@router.callback_query(F.data.startswith("s:"))
async def cb_select_season_page(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data or not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    parts = callback.data.split(":")
    if len(parts) != 5 or not all(p.isdigit() for p in parts[2:]):
        await callback.answer()
        return
    code, vi, si, pg = parts[1], int(parts[2]), int(parts[3]), int(parts[4])
    item = cat.load_catalog().get(code)
    if not cat.is_episodic(item) or vi >= len(item.get("voices", {})):
        await callback.answer("Данные обновились.", show_alert=True)
        return
    voices = list(item["voices"].keys())
    if si >= len(cat.sorted_season_keys(item["voices"][voices[vi]])):
        await callback.answer("Сезоны обновились.", show_alert=True)
        return
    text, markup = cat.build_episodes_view(
        callback.from_user.id, code, item, vi, si, pg, format_timer_text(), webapp_url=WEBAPP_URL or None
    )
    await edit_card_message(callback, bot, text, markup, keep_photo=True)
    active_menus[callback.message.chat.id] = (callback.message.message_id, code, vi, si)
    await callback.answer()


@router.callback_query(F.data.startswith("e:"))
async def cb_episode_from_menu(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    parts = (callback.data or "").split(":")
    if len(parts) == 5 and all(p.isdigit() for p in parts[2:]):
        await send_series_episode(
            callback, bot, parts[1], int(parts[2]), int(parts[3]), int(parts[4]), from_next_btn=False
        )


@router.callback_query(F.data.startswith("n:"))
async def cb_episode_next(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    parts = (callback.data or "").split(":")
    if len(parts) == 5 and all(p.isdigit() for p in parts[2:]):
        await send_series_episode(
            callback, bot, parts[1], int(parts[2]), int(parts[3]), int(parts[4]), from_next_btn=True
        )


@router.callback_query(F.data.startswith("ep_"))
async def cb_legacy_episode(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    cat.upsert_user(callback.from_user)
    if not await is_subscribed(bot, user_id):
        await callback.answer("Доступно подписчикам канала.", show_alert=True)
        return
    if not check_cooldown(user_id, VIDEO_COOLDOWN_SECONDS):
        await callback.answer("Не так быстро, подождите секунду ⏳")
        return
    raw_id = callback.data.split("_", maxsplit=1)[1]
    if not raw_id.isdigit():
        await callback.answer("Некорректный ID серии.", show_alert=True)
        return
    chat_id, msg_id = callback.message.chat.id, int(raw_id)
    vip = cat.is_vip(user_id)
    try:
        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=msg_id,
            protect_content=not vip,
            reply_markup=cat.build_return_app_markup("🍿 Вернуться в приложение", WEBAPP_URL or None),
        )
        cat.schedule_video_delete(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
        cat.log_view(user_id, f"ep_{msg_id}", msg_id)
        await callback.answer(f"Серия отправлена! Удалится через {format_timer_text()}.")
        new_achs = cat.check_view_achievements(user_id, f"ep_{msg_id}")
        if new_achs:
            await notify_new_achievements(bot, chat_id, new_achs)
    except TelegramBadRequest:
        await callback.answer("Серия не найдена в базе.", show_alert=True)


# ===================== ВХОД ДЛЯ ПОЛЬЗОВАТЕЛЕЙ (ТОЛЬКО ПРИЛОЖЕНИЕ) =====================

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    chat_id, user_id = message.chat.id, message.from_user.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    if not command.args:
        await send_main_menu(bot, chat_id, user_id, message.from_user.full_name)
        return
    if not await is_subscribed(bot, user_id):
        await send_main_menu(bot, chat_id, user_id, message.from_user.full_name)
        return
    await process_start_arg(bot, chat_id, user_id, command.args)


@router.message()
async def handle_any_user_message(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    chat_id, user_id = message.chat.id, message.from_user.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    await send_main_menu(bot, chat_id, user_id, message.from_user.full_name)


# ===================== ЗАПУСК =====================

async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise ValueError("Не задана переменная окружения BOT_TOKEN")
    cat.init_sqlite()
    cat.load_catalog()

    bot = Bot(token=BOT_TOKEN)
    username = await get_bot_username(bot)
    webapp_runner = await start_webapp_server(
        bot,
        BOT_TOKEN,
        username,
        watch_handler=lambda uid, code: deliver_from_webapp(bot, uid, code),
        notify_handler=lambda code, voice, season, added: notify_subscribers(bot, code, voice, season, added),
        forward_handler=lambda aid, code, voice, season: start_forward_from_webapp(bot, aid, code, voice, season),
        sub_checker=lambda uid, force=False: is_subscribed(bot, uid, force=force),
        channel_info_getter=lambda: get_active_channel()[1],
    )

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="🍿 Открыть приложение КИНОБАЗА"),
        ]
    )
    dp = Dispatcher()
    dp.include_router(router)
    del_task = asyncio.create_task(deletion_worker(bot))
    trk_task = asyncio.create_task(tracker_worker(bot))
    try:
        await dp.start_polling(bot)
    finally:
        del_task.cancel()
        trk_task.cancel()
        await asyncio.gather(del_task, trk_task, return_exceptions=True)
        await webapp_runner.cleanup()
        await bot.session.close()
        cat.close_sqlite()


if __name__ == "__main__":
    asyncio.run(main())
