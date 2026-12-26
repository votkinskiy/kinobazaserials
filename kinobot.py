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
from webapp_server import start_webapp_server

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
STORAGE_CHANNEL_ID = -1005965413851  # ID закрытого канала-базы с видео
ADMIN_IDS = {977311156}              # Ваш Telegram ID (можно несколько через запятую)

# Проверка подписки на канал-витрину (оставьте MAIN_CHANNEL_ID = None, если не нужна)
MAIN_CHANNEL_ID = None
MAIN_CHANNEL_URL = "https://t.me/ваш_канал_витрина"

# Ссылка на Telegram Mini App (HTTPS-домен с Bothost, задаётся в переменной окружения WEBAPP_URL)
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()

# Настройки добровольной поддержки (донатов)
DONATE_STARS_AMOUNTS = [25, 50, 100, 250]
DONATE_DETAILS = os.getenv("SBP_DETAILS", "").strip()

# Отслеживание выхода новых серий (TMDB — по желанию, TVMaze работает без ключа)
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()
TRACK_CHECK_INTERVAL_SECONDS = 3 * 3600  # Проверка каждые 3 часа
TRACK_NOTIFY_HOUR_START = 9              # Автонапоминания с 09:00
TRACK_NOTIFY_HOUR_END = 23               # и до 22:59 по времени сервера
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)

DELETE_AFTER_SECONDS = 86400         # Автоудаление видео (24 часа)
VIDEO_COOLDOWN_SECONDS = 1.2
NAV_COOLDOWN_SECONDS = 0.3
REQUEST_COOLDOWN_SECONDS = 60
SBP_COOLDOWN_SECONDS = 60
REVIEW_COOLDOWN_SECONDS = 30
BROADCAST_DELAY_SECONDS = 0.05

router = Router()
# =============================================

BOT_USERNAME: str | None = None
last_click_ts: dict[int, float] = {}
last_request_ts: dict[int, float] = {}
last_sbp_ts: dict[int, float] = {}
last_review_ts: dict[int, float] = {}
USER_REQUEST_MODE: set[int] = set()
USER_SBP_MODE: set[int] = set()
USER_REVIEW_MODE: dict[int, str] = {}
active_menus: dict[int, tuple[int, str, int, int]] = {}
ADMIN_FORWARD_STATE: dict[int, dict] = {}
PENDING_NOTIFY: dict[int, dict] = {}
PENDING_BROADCAST: dict[int, dict] = {}
TRACK_CANDIDATES: dict[str, list[dict]] = {}
BROADCAST_RUNNING = False


# ===================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ =====================

def check_cooldown(user_id: int, cooldown: float) -> bool:
    now = time.monotonic()
    if now - last_click_ts.get(user_id, 0.0) < cooldown:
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
        channel_url_or_none(),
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


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if not MAIN_CHANNEL_ID:
        return True
    try:
        member = await bot.get_chat_member(chat_id=MAIN_CHANNEL_ID, user_id=user_id)
        status = member.status.value if hasattr(member.status, "value") else str(member.status)
        if status in ("creator", "administrator", "member"):
            return True
        return status == "restricted" and getattr(member, "is_member", False)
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
            ep_type = str(ep.get("type") or "regular")
            if ep_type != "regular":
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


async def check_all_trackers(
    bot: Bot, force_notify: bool = False
) -> tuple[int, int]:
    """Проверяет все отслеживаемые сериалы/шоу. Возвращает (проверено, отправлено_напоминаний)."""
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
                if in_quiet_hours:
                    continue
                if tr["snooze_until"] > now_ts:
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
                should_notify = False
                if snooze_due:
                    should_notify = True
                elif today_wd in days_raw and (force_notify or tr["last_notified_date"] != today_iso):
                    should_notify = True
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
    builder.button(text="▶️ Открыть шоу" if is_show else "▶️ Открыть сериал", callback_data=f"open:{code}")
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
            text=f"📣 Рассылка завершена.\n• Доставлено: {sent}\n• Заблокировали бота: {blocked}\n• Других ошибок: {failed}",
        )
    finally:
        BROADCAST_RUNNING = False


# ===================== INLINE-РЕЖИМ (@bot запрос) =====================

@router.inline_query()
async def inline_search_handler(inline_query: InlineQuery, bot: Bot) -> None:
    cat.upsert_user(inline_query.from_user)
    username = await get_bot_username(bot)
    matches = cat.search_catalog_items((inline_query.query or "").strip(), limit=20)
    results, fallback_articles = [], []
    kind_map = {"movie": "Фильм", "show": "Шоу", "series": "Сериал"}

    for code, item in matches:
        title = cat.format_title(code, item)
        icon = cat.item_icon(item)
        kind_label = kind_map.get(item["type"], "Сериал")
        extra_desc = f" · {cat.count_series_episodes(item)} {cat.ep_word(item, 'short')}" if cat.is_episodic(item) else ""
        likes, dislikes = cat.get_rating_counts(code)
        rate_str = f" · 👍 {likes}" + (f" / 👎 {dislikes}" if dislikes else "") if (likes or dislikes) else ""
        markup = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="▶️ Смотреть в KINOBAZA", url=f"https://t.me/{username}?start={code}")]]
        )
        caption = f"{icon} <b>{html.escape(title)}</b>\nКатегория: {kind_label}{extra_desc}{rate_str}\n\nСмотрите бесплатно и без рекламы в <b>KINOBAZA</b> 🍿"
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
                    inline_keyboard=[[InlineKeyboardButton(text="🍿 Открыть KINOBAZA", url=f"https://t.me/{username}?start=menu")]]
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
        card_kb = cat.build_movie_card_markup(
            user_id, stat_code, item, bot_username=await get_bot_username(bot)
        )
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
        await send_main_menu(bot, chat_id, user_id)
        return

    if low.startswith("prof_") and low[5:].isdigit():
        target_uid = int(low[5:])
        if target_uid == user_id:
            text, markup = cat.build_profile_view(
                user_id, cat.get_user_name(user_id), bot_username=await get_bot_username(bot)
            )
        else:
            text, markup = cat.build_public_profile_view(target_uid)
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    if low.startswith("duo_"):
        sid = low[4:]
        status, sess = cat.join_match_session(sid, user_id)
        if status in ("not_found", "full"):
            text, markup = cat.build_duo_intro_view()
            prefix = (
                "Комната не найдена или устарела."
                if status == "not_found"
                else "В этой комнате уже есть два участника. Создайте новую!"
            )
            await send_service_text(bot, chat_id, f"{prefix}\n\n{text}", reply_markup=markup)
            return
        if status == "joined" and sess:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="▶️ Перейти к выбору", callback_data=f"duo:go:{sid}")]]
            )
            await send_with_retry(
                lambda: bot.send_message(
                    chat_id=sess["creator_id"],
                    text=f"🎉 <b>{html.escape(cat.get_user_name(user_id))}</b> присоединился к вашему «Киновечеру на двоих»! Пора выбирать кино 🍿",
                    reply_markup=kb,
                    parse_mode="HTML",
                )
            )
        text, markup = cat.build_duo_vote_view(sid, user_id, await get_bot_username(bot))
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    content_type, data = cat.parse_start_arg(clean)
    if content_type == "invalid" or not data:
        home_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
        )
        await send_service_text(
            bot,
            chat_id,
            "Некорректная ссылка. Попробуйте найти фильм, сериал или шоу через меню.",
            reply_markup=home_kb,
        )
        return

    if content_type == "catalog_movie":
        code = data[0]
        item = cat.load_catalog().get(code)
        if not item:
            await send_service_text(bot, chat_id, "Фильм не найден в базе.")
            return
        await send_movie_video(
            bot, chat_id, user_id, item["msg_id"], code, cat.format_title(code, item), item.get("poster"), item=item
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
    user_id, chat_id = callback.from_user.id, callback.message.chat.id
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
    await callback.answer(
        f"{cat.ep_word(item, 'cap')} {ep_idx + 1} {'отправлен' if item['type'] == 'show' else 'отправлена'}! Удалится через {format_timer_text()}."
    )

    page = ep_idx // cat.EPISODES_PER_PAGE
    username = await get_bot_username(bot)
    if from_continue:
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
            [InlineKeyboardButton(text="📊 Просмотры за сегодня (кто и что)", callback_data="adm:today:users:0")],
            [InlineKeyboardButton(text="📡 Отслеживание новых серий", callback_data="trk:list:0")],
        ]
    )
    await message.answer(
        "<b>Команды администратора</b>\n\n"
        "• <code>/tracked</code> — список сериалов/шоу и статус слежки\n"
        "• <code>/track код [название]</code> — найти и привязать вручную в TMDB/TVMaze\n"
        "• <code>/track_day код пт</code> — напоминать по дням недели (можно: <code>вт, пт</code>)\n"
        "• <code>/track_check</code> — проверить выход новых серий прямо сейчас\n"
        "• <code>/untrack код</code> — отключить слежку за сериалом\n"
        "• <code>/setmenu</code> — картинка главного меню (<code>/setmenu del</code> — удалить)\n"
        "• <code>/add код [s2] 10-14 [| Название | год]</code> — добавить сериал (можно в подписи к фото)\n"
        "• <code>/addsh код [s2] 10-14 [| Название | год]</code> — добавить шоу (можно в подписи к фото)\n"
        "• <code>/addv код | Озвучка | сезон | 10-14</code> — добавить серии/выпуски в озвучку\n"
        "• <code>/addm код ID | Название | год</code> — добавить фильм (можно в подписи к фото)\n"
        "• <code>/poster код</code> — задать обложку (<code>/poster код del</code> — удалить)\n"
        "• <code>/title код Название | год</code> — изменить название и год\n"
        "• <code>/fwd код [s2] [| Озвучка]</code> — пересылка видео (<code>/fwdsh</code> — шоу, <code>/done</code> — завершить)\n"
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
    cmd_name = "/addsh" if item_type == "show" else "/add"
    example = "/addsh ostrova 10-15 | Три острова | 2026" if item_type == "show" else "/add fallout 10-17 | Фоллаут | 2024"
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

    voice = cat.default_voice_for(cat.load_catalog().get(code))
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
    link = f"https://t.me/{await get_bot_username(bot)}?start={code}"
    poster_line = "🖼 Обложка: установлена\n" if updated_item.get("poster") else ""
    notify_line = ""
    if added > 0:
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
        f"Ссылка: https://t.me/{await get_bot_username(bot)}?start={code}{notify_line}"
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
    if existing and cat.is_episodic(existing):
        await message.answer("Этот код уже занят сериалом или шоу.")
        return
    poster = extract_poster_id(message) or (existing.get("poster") if existing else None)
    catalog_data[code] = {"type": "movie", "title": title, "year": year, "msg_id": msg_id, "poster": poster}
    cat.save_catalog(catalog_data)
    poster_line = "🖼 Обложка: установлена\n" if poster else ""
    await message.answer(
        f"Фильм сохранён!\n🎬 {cat.format_title(code, catalog_data[code])} (ID: {msg_id})\n"
        f"{poster_line}Ссылка: https://t.me/{await get_bot_username(bot)}?start={code}"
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


@router.message(Command("fwd", "fwdsh"))
async def admin_start_fwd(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    is_show_cmd = (command.command or "").lower() == "fwdsh"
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
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Готово (завершить)", callback_data="fwd_done")
    await message.answer(
        f"Режим пересылки включён для {'шоу' if item_type == 'show' else 'сериала'} <b>{html.escape(code)}</b>\n"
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
    link = f"https://t.me/{await get_bot_username(bot)}?start={code}"
    text = f"Режим пересылки завершён.\nКод: {code} ({state['voice']}, Сезон {state['season']})\nДобавлено видео: {added_count}\nСсылка: {link}"

    if added_count > 0:
        if cat.get_tracker(code):
            cat.update_tracker_check(code, note="Обновлён пользователем", clear_snooze=True)
        else:
            asyncio.create_task(auto_link_and_announce(bot, chat_id, code))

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
    link = f"https://t.me/{await get_bot_username(bot)}?start={code}"
    poster_status = "есть ✅" if item.get("poster") else "нет"
    likes, dislikes = cat.get_rating_counts(code)
    rev_cnt = cat.count_approved_reviews(code)
    if item["type"] == "movie":
        await message.answer(
            f"🎬 {cat.format_title(code, item)} [код: {code}]\nОбложка: {poster_status} | Оценки: 👍 {likes} / 👎 {dislikes} | Отзывы: {rev_cnt}\nID в базе: {item['msg_id']}\nСсылка: {link}"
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
        f"Обложка: {poster_status} | Оценки: 👍 {likes} / 👎 {dislikes} | Отзывы: {rev_cnt}",
        f"Трекер серий: {trk_line}",
        f"Ссылка: {link}",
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
        await message.answer("База пока пуста. Добавьте сериал (/add), шоу (/addsh) или фильм (/addm).")
        return
    username = await get_bot_username(bot)
    lines = ["Каталог бота:"]
    for code, item in catalog_data.items():
        link = f"https://t.me/{username}?start={code}"
        p_icon = " 🖼" if item.get("poster") else ""
        if item["type"] == "movie":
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
    viewers_today = conn.execute("SELECT COUNT(DISTINCT user_id) FROM views WHERE viewed_at >= ?", (today_ts,)).fetchone()[0]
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
    top_rows = conn.execute("SELECT code, COUNT(*) AS cnt FROM views GROUP BY code ORDER BY cnt DESC LIMIT 10").fetchall()
    catalog_data = cat.load_catalog()

    lines = [
        "📊 Статистика бота:",
        f"• Пользователей всего: {total_users} (активных: {active_users}, заблокировали: {total_users - active_users})",
        f"• Сегодня смотрели: {viewers_today} чел. ({views_today} просм.)",
        f"• Просмотров: {views_24h} за 24 ч. | {views_7d} за 7 дн. | {views_all} всего",
        f"• Подписок: {total_subs} | Избранное: {total_favs} | Оценок: {total_votes}",
        f"• Отзывов: {total_revs} | Выдано ачивок: {total_achs}",
        f"• Видео ждут автоудаления: {pending_dels} | Записей в каталоге: {len(catalog_data)}",
    ]
    if top_rows:
        lines.append("\n🔥 Топ-10 популярных:")
        for i, (code, cnt) in enumerate(top_rows, start=1):
            label = cat.format_title(code, catalog_data[code]) if code in catalog_data else code
            lines.append(f"{i}. {label} — {cnt} просм.")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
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
    uname = f" (@{html.escape(user.username)})" if user.username else ""
    admin_text = (
        f"⭐ <b>Новый донат в боте!</b>\n\n"
        f"👤 От: <a href=\"tg://user?id={user.id}\">{html.escape(user.full_name or 'Зритель')}</a>{uname} [<code>{user.id}</code>]\n"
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
            bot, chat_id, f"⏳ Вы недавно уже отправляли уведомление. Попробуйте через {wait} сек.", reply_markup=home_kb
        )
        return
    last_sbp_ts[user_id] = now
    uname = f" (@{html.escape(user.username)})" if user.username else ""
    admin_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❤️ Поблагодарить (+ ачивка Меценат)", callback_data=f"sbp_ok:{user_id}")],
            [InlineKeyboardButton(text="🗑 Закрыть", callback_data="sbp_hide")],
        ]
    )
    admin_text = (
        f"💸 <b>Уведомление о переводе по СБП!</b>\n\n"
        f"👤 От: <a href=\"tg://user?id={user_id}\">{html.escape(user.full_name or 'Зритель')}</a>{uname} [<code>{user_id}</code>]\n"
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


# ===================== CALLBACK-ОБРАБОТЧИКИ ТРЕКЕРА =====================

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
        code,
        source=source,
        ext_id=ext_id,
        ext_title=ext_title,
        ext_year=ext_year,
        reset_notify=True,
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
    if isinstance(callback.message, Message) and cat.get_setting("menu_photo"):
        chat_id = callback.message.chat.id
        active_menus.pop(chat_id, None)
        await safe_delete_result(bot, chat_id, callback.message.message_id)
        await send_main_menu(bot, chat_id, callback.from_user.id, callback.from_user.full_name)
    else:
        text, markup = cat.build_main_menu_view(
            callback.from_user.id,
            channel_url_or_none(),
            full_name=callback.from_user.full_name,
            webapp_url=WEBAPP_URL or None,
        )
        await edit_card_message(callback, bot, text, markup, keep_photo=False)
    await callback.answer()


@router.callback_query(F.data == "m:prof")
async def cb_menu_profile(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    reset_user_modes(callback.from_user.id)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = cat.build_profile_view(
        callback.from_user.id, callback.from_user.full_name, bot_username=await get_bot_username(bot)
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
    text, markup = cat.build_duo_room_created_view(sid, await get_bot_username(bot))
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
    text, markup = cat.build_duo_vote_view(sid, callback.from_user.id, await get_bot_username(bot))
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

    if cat.record_match_vote(sid, user_id, code, vote):
        item = cat.load_catalog().get(code)
        sess = cat.get_match_session(sid)
        if item and sess and sess["partner_id"]:
            match_text = (
                f"🎉 <b>Совпадение в «Киновечере на двоих»!</b>\n\n"
                f"Вы оба выбрали: {cat.item_icon(item)} <b>{html.escape(cat.format_title(code, item))}</b>\n"
                "Приятного просмотра! 🍿"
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

    text, markup = cat.build_duo_vote_view(sid, user_id, await get_bot_username(bot))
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
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text or callback.message.text or ''}\n\n<b>{note}</b>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
    await callback.answer("Готово!")


@router.callback_query(F.data == "sbp_hide")
async def cb_sbp_hide(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text or callback.message.text or ''}\n\n<i>🗑 Закрыто</i>",
            parse_mode="HTML",
        )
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
    text, markup = cat.build_random_view((callback.data or "").split(":", maxsplit=2)[2])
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
    item = cat.load_catalog().get(parts[2])
    if not item:
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    text, markup = cat.build_reviews_view(parts[2], item, int(parts[3]))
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
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text or callback.message.text or ''}\n\n<b>✅ Одобрено и опубликовано</b>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
    await callback.answer("Одобрено!")


@router.callback_query(F.data.startswith("rev_no:"))
async def cb_review_reject(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    raw_id = (callback.data or "").split(":", maxsplit=1)[1]
    if raw_id.isdigit():
        cat.set_review_status(int(raw_id), "rejected")
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text or callback.message.text or ''}\n\n<i>❌ Отклонено</i>",
            parse_mode="HTML",
        )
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
        new_rows = [
            [
                btn.model_copy(update={"text": "💔 Из избранного" if now_fav else "❤️ В избранное"})
                if btn.callback_data == f"fav:{code}"
                else btn
                for btn in row
            ]
            for row in callback.message.reply_markup.inline_keyboard
        ]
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
    if len(parts) != 3 or parts[2] not in ("1", "-1") or parts[1] not in cat.load_catalog():
        await callback.answer()
        return
    code, vote = parts[1], int(parts[2])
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
    await callback.answer("Спасибо за оценку! 👍" if new_vote == 1 else ("Оценка учтена 👎" if new_vote == -1 else "Оценка снята"))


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
    text, markup = cat.build_admin_today_view(
        mode=parts[2] if parts[2] in ("users", "log") else "users", page=int(parts[3])
    )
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
    note = "✅ Выполнено (зритель уведомлён)" if delivered else "✅ Выполнено (зритель заблокировал бота)"
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text or callback.message.text or ''}\n\n<b>{note}</b>",
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
    await callback.answer("Отмечено как выполненное!")


@router.callback_query(F.data == "req_hide")
async def cb_req_hide(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or callback.from_user.id not in ADMIN_IDS:
        await callback.answer()
        return
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text or callback.message.text or ''}\n\n<i>🗑 Закрыто без уведомления</i>",
            parse_mode="HTML",
        )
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
        await send_main_menu(bot, chat_id, user_id, callback.from_user.full_name)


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


@router.callback_query(F.data.startswith("open:"))
async def cb_open_item(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id, chat_id = callback.from_user.id, callback.message.chat.id
    cat.upsert_user(callback.from_user)
    reset_user_modes(user_id)
    code = callback.data.split(":", maxsplit=1)[1]
    item = cat.load_catalog().get(code)
    if not item:
        await callback.answer("Запись не найдена или удалена.", show_alert=True)
        return
    if not check_cooldown(user_id, VIDEO_COOLDOWN_SECONDS if item["type"] == "movie" else NAV_COOLDOWN_SECONDS):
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
            bot, chat_id, user_id, item["msg_id"], code, cat.format_title(code, item), item.get("poster"), item=item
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
        callback.from_user.id, code, item, bot_username=await get_bot_username(bot)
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
    username = await get_bot_username(bot)
    if len(cat.sorted_season_keys(item["voices"][voices[vi]])) > 1:
        active_menus.pop(callback.message.chat.id, None)
        text, markup = cat.build_seasons_view(callback.from_user.id, code, item, vi, bot_username=username)
    else:
        text, markup = cat.build_episodes_view(
            callback.from_user.id, code, item, vi, 0, 0, format_timer_text(), bot_username=username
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
        callback.from_user.id, parts[1], item, int(parts[2]), bot_username=await get_bot_username(bot)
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
        callback.from_user.id, code, item, vi, si, pg, format_timer_text(), bot_username=await get_bot_username(bot)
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


@router.callback_query(F.data.startswith("c:"))
async def cb_continue_episode(callback: CallbackQuery, bot: Bot) -> None:
    cat.upsert_user(callback.from_user)
    parts = (callback.data or "").split(":")
    if len(parts) == 5 and all(p.isdigit() for p in parts[2:]):
        await send_series_episode(
            callback, bot, parts[1], int(parts[2]), int(parts[3]), int(parts[4]), from_next_btn=False, from_continue=True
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
        new_rows = [
            [
                btn.model_copy(update={"text": cat.sub_button_text(item, now_sub)})
                if btn.callback_data == f"sub:{code}"
                else btn
                for btn in row
            ]
            for row in callback.message.reply_markup.inline_keyboard
        ]
        try:
            await callback.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup(inline_keyboard=new_rows)
            )
        except TelegramBadRequest:
            pass
    what = "новых выпусков" if item.get("type") == "show" else "новых серий"
    await callback.answer(
        f"Вы подписались на уведомления о выходе {what}! 🔔" if now_sub else "Уведомления отключены. 🔕"
    )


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
    chat_id, msg_id = callback.message.chat.id, int(raw_id)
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
    chat_id, user_id = message.chat.id, message.from_user.id
    reset_user_modes(user_id)
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    if not command.args:
        await send_main_menu(bot, chat_id, user_id, message.from_user.full_name)
        return
    if not await is_subscribed(bot, user_id):
        await send_subscribe_prompt(bot, chat_id, user_id, command.args)
        return
    await process_start_arg(bot, chat_id, user_id, command.args)


@router.message(Command("menu"))
async def cmd_menu(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    await clear_old_messages(bot, message.chat.id)
    cat.track_service_message(message.chat.id, message.message_id)
    await send_main_menu(bot, message.chat.id, message.from_user.id, message.from_user.full_name)


@router.message(Command("profile"))
async def cmd_profile(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    await clear_old_messages(bot, message.chat.id)
    cat.track_service_message(message.chat.id, message.message_id)
    text, markup = cat.build_profile_view(
        message.from_user.id, message.from_user.full_name, bot_username=await get_bot_username(bot)
    )
    await send_service_text(bot, message.chat.id, text, reply_markup=markup)


@router.message(Command("duo"))
async def cmd_duo(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    await clear_old_messages(bot, message.chat.id)
    cat.track_service_message(message.chat.id, message.message_id)
    text, markup = cat.build_duo_intro_view()
    await send_service_text(bot, message.chat.id, text, reply_markup=markup)


@router.message(Command("catalog"))
async def cmd_catalog(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    await clear_old_messages(bot, message.chat.id)
    cat.track_service_message(message.chat.id, message.message_id)
    text, markup = cat.build_catalog_page_view("new", 0)
    await send_service_text(bot, message.chat.id, text, reply_markup=markup)


@router.message(Command("search"))
async def cmd_search(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    await clear_old_messages(bot, message.chat.id)
    cat.track_service_message(message.chat.id, message.message_id)
    text, markup = cat.build_search_help_view()
    await send_service_text(bot, message.chat.id, text, reply_markup=markup)


@router.message(Command("subs"))
async def cmd_subs(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    await clear_old_messages(bot, message.chat.id)
    cat.track_service_message(message.chat.id, message.message_id)
    text, markup = cat.build_my_subs_view(message.from_user.id)
    await send_service_text(bot, message.chat.id, text, reply_markup=markup)


@router.message(Command("request"))
async def cmd_request(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    await clear_old_messages(bot, message.chat.id)
    cat.track_service_message(message.chat.id, message.message_id)
    reset_user_modes(message.from_user.id)
    USER_REQUEST_MODE.add(message.from_user.id)
    text, markup = cat.build_request_prompt_view()
    await send_service_text(bot, message.chat.id, text, reply_markup=markup)


@router.message(Command("donate"))
async def cmd_donate(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    reset_user_modes(message.from_user.id)
    await clear_old_messages(bot, message.chat.id)
    cat.track_service_message(message.chat.id, message.message_id)
    text, markup = cat.build_donate_view(DONATE_STARS_AMOUNTS, DONATE_DETAILS)
    await send_service_text(bot, message.chat.id, text, reply_markup=markup)


@router.message()
async def handle_search_and_other(message: Message, bot: Bot) -> None:
    cat.upsert_user(message.from_user)
    chat_id, user_id = message.chat.id, message.from_user.id
    await clear_old_messages(bot, chat_id)
    cat.track_service_message(chat_id, message.message_id)
    query = (message.text or "").strip()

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
            await send_main_menu(bot, chat_id, user_id, message.from_user.full_name)
            return
        if len(query) < 5 or query.startswith("/"):
            USER_REVIEW_MODE[user_id] = code
            text, markup = cat.build_review_prompt_view(code, item)
            await send_service_text(
                bot, chat_id, f"Отзыв слишком короткий (от 5 до 200 символов).\n\n{text}", reply_markup=markup
            )
            return
        now = time.monotonic()
        wait = int(REVIEW_COOLDOWN_SECONDS - (now - last_review_ts.get(user_id, 0.0)))
        if wait > 0:
            await send_service_text(bot, chat_id, f"⏳ Попробуйте через {wait} сек.", reply_markup=back_kb)
            return
        last_review_ts[user_id] = now
        rev_text = query[:200]
        rev_id = cat.add_review(user_id, code, rev_text)
        user = message.from_user
        uname = f" (@{html.escape(user.username)})" if user.username else ""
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
            f"🎬 Тайтл: {cat.item_icon(item)} <b>{html.escape(cat.format_title(code, item))}</b> [<code>{code}</code>]\n"
            f"👤 От: <a href=\"tg://user?id={user_id}\">{html.escape(user.full_name or 'Зритель')}</a>{uname} [<code>{user_id}</code>]\n"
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
            "✅ <b>Отзыв отправлен на проверку!</b>\n\nПосле одобрения он появится в карточке.",
            reply_markup=back_kb,
        )
        return

    if user_id in USER_SBP_MODE:
        USER_SBP_MODE.discard(user_id)
        if not query or query.startswith("/"):
            await send_main_menu(bot, chat_id, user_id, message.from_user.full_name)
            return
        await send_sbp_notice_to_admins(bot, message.from_user, chat_id, comment=query)
        return

    if user_id in USER_REQUEST_MODE:
        USER_REQUEST_MODE.discard(user_id)
        home_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
        )
        if len(query) < 2 or query.startswith("/"):
            USER_REQUEST_MODE.add(user_id)
            text, markup = cat.build_request_prompt_view()
            await send_service_text(
                bot, chat_id, f"Напишите название текстом (от 2 символов).\n\n{text}", reply_markup=markup
            )
            return
        now = time.monotonic()
        wait = int(REQUEST_COOLDOWN_SECONDS - (now - last_request_ts.get(user_id, 0.0)))
        if wait > 0:
            await send_service_text(
                bot, chat_id, f"⏳ Вы недавно уже отправляли заявку. Попробуйте через {wait} сек.", reply_markup=home_kb
            )
            return
        last_request_ts[user_id] = now
        req_text = query[:500]
        user = message.from_user
        uname = f" (@{html.escape(user.username)})" if user.username else ""
        admin_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✅ Добавлено (уведомить зрителя)", callback_data=f"req_done:{user_id}")],
                [InlineKeyboardButton(text="🗑 Закрыть", callback_data="req_hide")],
            ]
        )
        admin_msg = (
            f"📩 <b>Новая заявка в стол заказов</b>\n\n"
            f"👤 От: <a href=\"tg://user?id={user_id}\">{html.escape(user.full_name or 'Зритель')}</a>{uname} [<code>{user_id}</code>]\n"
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
            "Как только добавим — бот пришлёт уведомление.",
            reply_markup=home_kb,
        )
        return

    if len(query) < 2 or query.startswith("/"):
        await send_main_menu(bot, chat_id, user_id, message.from_user.full_name)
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
        bot, chat_id, f"🔎 Результаты по запросу «{html.escape(query)}»:", reply_markup=builder.as_markup()
    )


# ===================== ЗАПУСК =====================

async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise ValueError("Не задана переменная окружения BOT_TOKEN")
    cat.init_sqlite()
    cat.load_catalog()

    bot = Bot(token=BOT_TOKEN)
    username = await get_bot_username(bot)
    webapp_runner = await start_webapp_server(bot, BOT_TOKEN, username)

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