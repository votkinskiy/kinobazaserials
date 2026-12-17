import asyncio
import copy
import html
import json
import logging
import os
import random
import re
import sqlite3
import time
from pathlib import Path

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
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
STORAGE_CHANNEL_ID = -1005965413851  # ID закрытого канала-базы с видео
ADMIN_IDS = {977311156}              # Ваш Telegram ID (можно несколько через запятую)

# Проверка подписки на канал-витрину:
# Заполните ID и ссылку (бот должен быть админом в этом канале).
# Если проверка НЕ нужна — оставьте MAIN_CHANNEL_ID = None
MAIN_CHANNEL_ID = None               # Например: -1009876543210
MAIN_CHANNEL_URL = "https://t.me/ваш_канал_витрина"

# Таймер автоудаления видео в секундах (максимум Telegram — 48 часов = 172800 сек.)
DELETE_AFTER_SECONDS = 86400         # 24 часа

EPISODES_PER_PAGE = 15               # Кнопок серий на одной странице
CATALOG_PER_PAGE = 8                 # Позиций каталога на одной странице
VIDEO_COOLDOWN_SECONDS = 1.2         # Антиспам для выдачи видео (сек.)
NAV_COOLDOWN_SECONDS = 0.3           # Антиспам для навигации по меню (сек.)
BROADCAST_DELAY_SECONDS = 0.05       # Пауза между сообщениями при рассылке

DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "series.json"
SQLITE_PATH = DATA_DIR / "bot_state.db"

DEFAULT_VOICE = "Основная"
CODE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")

router = Router()
# =============================================

db: sqlite3.Connection | None = None
CATALOG_CACHE: dict[str, dict] = {}
BOT_USERNAME: str | None = None

last_click_ts: dict[int, float] = {}
# chat_id -> (menu_msg_id, code, voice_idx, season_idx)
active_menus: dict[int, tuple[int, str, int, int]] = {}
# admin_id -> {"code": str, "voice": str, "season": str, "added_ids": list[int]}
ADMIN_FORWARD_STATE: dict[int, dict] = {}
# admin_id -> {"code": str, "voice": str, "season": str, "count": int}
PENDING_NOTIFY: dict[int, dict] = {}
# admin_id -> {"mode": "text"|"copy", "text": str|None, "chat_id": int|None, "msg_id": int|None}
PENDING_BROADCAST: dict[int, dict] = {}
BROADCAST_RUNNING = False


# ===================== SQLITE =====================

def init_sqlite() -> sqlite3.Connection:
    conn = sqlite3.connect(SQLITE_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL,
            is_blocked INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS watched (
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            msg_id INTEGER NOT NULL,
            watched_at REAL NOT NULL,
            PRIMARY KEY (user_id, code, msg_id)
        );
        CREATE TABLE IF NOT EXISTS subscriptions (
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (user_id, code)
        );
        CREATE TABLE IF NOT EXISTS views (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            msg_id INTEGER NOT NULL,
            viewed_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_views_ts ON views (viewed_at);
        CREATE INDEX IF NOT EXISTS idx_views_code ON views (code);
        CREATE INDEX IF NOT EXISTS idx_views_user ON views (user_id, viewed_at);
        CREATE TABLE IF NOT EXISTS delete_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            delete_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_del_at ON delete_queue (delete_at);
        CREATE TABLE IF NOT EXISTS service_messages (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            PRIMARY KEY (chat_id, message_id)
        );
        CREATE TABLE IF NOT EXISTS pending_starts (
            user_id INTEGER PRIMARY KEY,
            arg TEXT NOT NULL
        );
        """
    )
    conn.commit()
    return conn


def get_db() -> sqlite3.Connection:
    global db
    if db is None:
        db = init_sqlite()
    return db


def upsert_user(user) -> None:
    if not user:
        return
    conn = get_db()
    now = time.time()
    conn.execute(
        """
        INSERT INTO users (user_id, username, first_name, first_seen, last_seen, is_blocked)
        VALUES (?, ?, ?, ?, ?, 0)
        ON CONFLICT(user_id) DO UPDATE SET
            username = excluded.username,
            first_name = excluded.first_name,
            last_seen = excluded.last_seen,
            is_blocked = 0
        """,
        (user.id, user.username, user.first_name, now, now),
    )
    conn.commit()


def mark_user_blocked(user_id: int) -> None:
    conn = get_db()
    conn.execute("UPDATE users SET is_blocked = 1 WHERE user_id = ?", (user_id,))
    conn.commit()


def get_active_user_ids() -> list[int]:
    rows = get_db().execute("SELECT user_id FROM users WHERE is_blocked = 0").fetchall()
    return [r[0] for r in rows]


def mark_watched(user_id: int, code: str, msg_id: int) -> None:
    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO watched (user_id, code, msg_id, watched_at) VALUES (?, ?, ?, ?)",
        (user_id, code, msg_id, time.time()),
    )
    conn.commit()


def get_watched_ids(user_id: int, code: str) -> set[int]:
    rows = get_db().execute(
        "SELECT msg_id FROM watched WHERE user_id = ? AND code = ?",
        (user_id, code),
    ).fetchall()
    return {r[0] for r in rows}


def log_view(user_id: int, code: str, msg_id: int) -> None:
    conn = get_db()
    conn.execute(
        "INSERT INTO views (user_id, code, msg_id, viewed_at) VALUES (?, ?, ?, ?)",
        (user_id, code, msg_id, time.time()),
    )
    conn.commit()


def get_user_history_codes(user_id: int, limit: int = 10) -> list[str]:
    rows = get_db().execute(
        """
        SELECT code, MAX(viewed_at) AS last_v
        FROM views
        WHERE user_id = ?
        GROUP BY code
        ORDER BY last_v DESC
        LIMIT ?
        """,
        (user_id, limit * 2),
    ).fetchall()
    return [r[0] for r in rows]


def get_popular_codes(limit: int = 10) -> list[tuple[str, int]]:
    rows = get_db().execute(
        "SELECT code, COUNT(*) AS cnt FROM views GROUP BY code ORDER BY cnt DESC LIMIT ?",
        (limit * 2,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def is_user_subscribed_series(user_id: int, code: str) -> bool:
    row = get_db().execute(
        "SELECT 1 FROM subscriptions WHERE user_id = ? AND code = ?",
        (user_id, code),
    ).fetchone()
    return row is not None


def get_user_subscribed_codes(user_id: int) -> list[str]:
    rows = get_db().execute(
        "SELECT code FROM subscriptions WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,),
    ).fetchall()
    return [r[0] for r in rows]


def toggle_series_subscription(user_id: int, code: str) -> bool:
    conn = get_db()
    if is_user_subscribed_series(user_id, code):
        conn.execute(
            "DELETE FROM subscriptions WHERE user_id = ? AND code = ?",
            (user_id, code),
        )
        conn.commit()
        return False
    conn.execute(
        "INSERT INTO subscriptions (user_id, code, created_at) VALUES (?, ?, ?)",
        (user_id, code, time.time()),
    )
    conn.commit()
    return True


def get_series_subscribers(code: str) -> list[int]:
    rows = get_db().execute(
        """
        SELECT s.user_id
        FROM subscriptions s
        LEFT JOIN users u ON u.user_id = s.user_id
        WHERE s.code = ? AND COALESCE(u.is_blocked, 0) = 0
        """,
        (code,),
    ).fetchall()
    return [r[0] for r in rows]


def remove_series_subscriptions(code: str) -> None:
    conn = get_db()
    conn.execute("DELETE FROM subscriptions WHERE code = ?", (code,))
    conn.commit()


def save_pending_start(user_id: int, arg: str) -> None:
    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO pending_starts (user_id, arg) VALUES (?, ?)",
        (user_id, arg),
    )
    conn.commit()


def pop_pending_start(user_id: int) -> str | None:
    conn = get_db()
    row = conn.execute(
        "SELECT arg FROM pending_starts WHERE user_id = ?", (user_id,)
    ).fetchone()
    if row:
        conn.execute("DELETE FROM pending_starts WHERE user_id = ?", (user_id,))
        conn.commit()
        return row[0]
    return None


def track_service_message(chat_id: int, message_id: int) -> None:
    conn = get_db()
    conn.execute(
        "INSERT OR IGNORE INTO service_messages (chat_id, message_id) VALUES (?, ?)",
        (chat_id, message_id),
    )
    conn.commit()


def pop_service_messages(chat_id: int) -> list[int]:
    conn = get_db()
    rows = conn.execute(
        "SELECT message_id FROM service_messages WHERE chat_id = ?", (chat_id,)
    ).fetchall()
    if rows:
        conn.execute("DELETE FROM service_messages WHERE chat_id = ?", (chat_id,))
        conn.commit()
    return [r[0] for r in rows]


def schedule_video_delete(chat_id: int, message_id: int, delay: int) -> None:
    conn = get_db()
    conn.execute(
        "INSERT INTO delete_queue (chat_id, message_id, delete_at) VALUES (?, ?, ?)",
        (chat_id, message_id, time.time() + delay),
    )
    conn.commit()


# ===================== КАТАЛОГ (data/series.json) =====================

def normalize_item(code: str, raw: object) -> dict | None:
    """Поддерживает старый формат {'serial1': [4,5,6]} и расширенный формат с озвучками/сезонами/фильмами."""
    if isinstance(raw, list):
        ids = [
            int(x) for x in raw
            if isinstance(x, int) or (isinstance(x, str) and x.isdigit())
        ]
        return {
            "type": "series",
            "title": code,
            "year": None,
            "voices": {DEFAULT_VOICE: {"1": ids}} if ids else {},
        }

    if isinstance(raw, dict):
        item_type = str(raw.get("type", "series")).lower()
        title = str(raw.get("title") or code)
        year_raw = raw.get("year")
        try:
            year = int(year_raw) if year_raw is not None else None
        except (TypeError, ValueError):
            year = None

        if item_type == "movie":
            mid = raw.get("msg_id")
            if isinstance(mid, int) or (isinstance(mid, str) and mid.isdigit()):
                return {"type": "movie", "title": title, "year": year, "msg_id": int(mid)}
            return None

        voices_raw = raw.get("voices")
        voices: dict[str, dict[str, list[int]]] = {}
        if isinstance(voices_raw, dict):
            for vname, seasons_raw in voices_raw.items():
                if not isinstance(seasons_raw, dict):
                    continue
                seasons_clean: dict[str, list[int]] = {}
                for snum, eplist in seasons_raw.items():
                    if isinstance(eplist, list):
                        clean_ids = [
                            int(x) for x in eplist
                            if isinstance(x, int) or (isinstance(x, str) and x.isdigit())
                        ]
                        if clean_ids:
                            seasons_clean[str(snum)] = clean_ids
                if seasons_clean:
                    voices[str(vname)] = seasons_clean
        return {"type": "series", "title": title, "year": year, "voices": voices}

    return None


def load_catalog() -> dict[str, dict]:
    if DB_PATH.exists():
        try:
            raw = json.loads(DB_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                normalized: dict[str, dict] = {}
                for code, val in raw.items():
                    item = normalize_item(str(code).lower(), val)
                    if item is not None:
                        normalized[str(code).lower()] = item
                CATALOG_CACHE.clear()
                CATALOG_CACHE.update(copy.deepcopy(normalized))
                return normalized
        except (json.JSONDecodeError, OSError) as exc:
            logging.error("Ошибка чтения %s: %s", DB_PATH, exc)
    return copy.deepcopy(CATALOG_CACHE)


def save_catalog(data: dict[str, dict]) -> None:
    CATALOG_CACHE.clear()
    CATALOG_CACHE.update(copy.deepcopy(data))
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    tmp_path = DB_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(DB_PATH)
    logging.info("Каталог сохранён в %s (записей: %d)", DB_PATH, len(data))


def sorted_season_keys(seasons: dict[str, list[int]]) -> list[str]:
    return sorted(seasons.keys(), key=lambda s: (int(s) if s.isdigit() else 999999, s))


def default_voice_for(item: dict | None) -> str:
    if not item or item.get("type") != "series":
        return DEFAULT_VOICE
    voices = list(item.get("voices", {}).keys())
    if not voices:
        return DEFAULT_VOICE
    if len(voices) == 1:
        return voices[0]
    if DEFAULT_VOICE in voices:
        return DEFAULT_VOICE
    return voices[0]


def format_title(code: str, item: dict) -> str:
    title = item.get("title") or code
    year = item.get("year")
    return f"{title} ({year})" if year else title


def count_series_episodes(item: dict) -> int:
    total = 0
    for seasons in item.get("voices", {}).values():
        for eplist in seasons.values():
            total += len(eplist)
    return total


def add_episodes_to_catalog(
    code: str,
    voice: str,
    season: str,
    new_ids: list[int],
    title: str | None = None,
    year: int | None = None,
) -> tuple[bool, int, int, str]:
    catalog = load_catalog()
    item = catalog.get(code)
    if item and item["type"] == "movie":
        return False, 0, 0, "Этот код уже занят фильмом."

    if not item:
        item = {"type": "series", "title": title or code, "year": year, "voices": {}}
    else:
        if title:
            item["title"] = title
        if year is not None:
            item["year"] = year

    voices = item.setdefault("voices", {})
    seasons = voices.setdefault(voice, {})
    existing = seasons.setdefault(season, [])

    added = 0
    for mid in new_ids:
        if mid not in existing:
            existing.append(mid)
            added += 1

    catalog[code] = item
    save_catalog(catalog)
    return True, added, len(existing), voice


# ===================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ =====================

def check_cooldown(user_id: int, cooldown: float) -> bool:
    now = time.monotonic()
    last = last_click_ts.get(user_id, 0.0)
    if now - last < cooldown:
        return False
    last_click_ts[user_id] = now
    return True


def has_real_channel_url() -> bool:
    return bool(
        MAIN_CHANNEL_URL
        and MAIN_CHANNEL_URL.startswith(("http://", "https://"))
        and "ваш_канал_витрина" not in MAIN_CHANNEL_URL
    )


def parse_episode_tokens(raw_text: str) -> list[int]:
    tokens = raw_text.replace("_", " ").replace(",", " ").split()
    ids: list[int] = []
    for token in tokens:
        if "-" in token:
            bounds = token.split("-")
            if len(bounds) == 2 and bounds[0].isdigit() and bounds[1].isdigit():
                start, end = int(bounds[0]), int(bounds[1])
                if start <= end and (end - start) <= 500:
                    ids.extend(range(start, end + 1))
                    continue
            return []
        elif token.isdigit():
            ids.append(int(token))
        else:
            return []
    return ids


def parse_start_arg(arg: str) -> tuple[str, list]:
    clean = arg.strip().lower()
    catalog = load_catalog()
    if clean in catalog:
        if catalog[clean]["type"] == "movie":
            return "catalog_movie", [clean]
        return "catalog_series", [clean]

    for prefix in ("m_", "film_"):
        if clean.startswith(prefix):
            val = clean[len(prefix):]
            if val.isdigit():
                return "movie", [int(val)]
            return "invalid", []

    if clean.startswith("s_"):
        body = clean[2:]
        parts = [p for p in body.split("_") if p]
        if "-" not in body and len(parts) == 2 and all(p.isdigit() for p in parts):
            start, end = int(parts[0]), int(parts[1])
            if start <= end and (end - start) <= 200:
                return "series", list(range(start, end + 1))
            return "invalid", []
        ids = parse_episode_tokens(body)
        if ids and len(ids) <= 300:
            return "series", ids
        return "invalid", []

    if clean.isdigit():
        return "movie", [int(clean)]

    return "invalid", []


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
    for msg_id in pop_service_messages(chat_id):
        await safe_delete_result(bot, chat_id, msg_id)


async def send_service_text(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "HTML",
) -> Message:
    msg = await bot.send_message(
        chat_id=chat_id,
        text=text,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )
    track_service_message(chat_id, msg.message_id)
    return msg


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
    save_pending_start(user_id, arg)
    builder = InlineKeyboardBuilder()
    builder.button(text="📢 Подписаться на канал", url=MAIN_CHANNEL_URL)
    builder.button(text="✅ Проверить подписку", callback_data="chk_sub")
    builder.adjust(1)
    await send_service_text(
        bot,
        chat_id,
        "Для доступа к фильмам и сериалам подпишитесь на наш основной канал и нажмите «Проверить подписку».",
        reply_markup=builder.as_markup(),
    )


def format_timer_text() -> str:
    if DELETE_AFTER_SECONDS >= 3600 and DELETE_AFTER_SECONDS % 3600 == 0:
        return f"{DELETE_AFTER_SECONDS // 3600} ч."
    minutes = max(1, DELETE_AFTER_SECONDS // 60)
    return f"{minutes} мин."


# ===================== ФОНОВЫЕ ЗАДАЧИ =====================

async def deletion_worker(bot: Bot) -> None:
    poll_interval = 5 if DELETE_AFTER_SECONDS < 120 else 15
    while True:
        try:
            conn = get_db()
            now = time.time()
            rows = conn.execute(
                "SELECT id, chat_id, message_id FROM delete_queue WHERE delete_at <= ? ORDER BY delete_at ASC LIMIT 50",
                (now,),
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
        except (TelegramBadRequest, Exception):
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
    catalog = load_catalog()
    item = catalog.get(code)
    if not item:
        return 0, 0

    subscribers = get_series_subscribers(code)
    if not subscribers:
        return 0, 0

    title = html.escape(format_title(code, item))
    extra = ""
    if len(item.get("voices", {})) > 1:
        extra += f"\n🎙 Озвучка: {html.escape(voice)}"
    extra += f"\n📂 Сезон {html.escape(season)} · добавлено серий: {added_count}"

    text = f"🔔 <b>Новые серии!</b>\n📺 {title}{extra}"
    builder = InlineKeyboardBuilder()
    builder.button(text="▶️ Открыть сериал", callback_data=f"open:{code}")
    markup = builder.as_markup()

    sent = 0
    blocked = 0
    for uid in subscribers:
        ok, is_blk = await send_with_retry(
            lambda u=uid: bot.send_message(
                chat_id=u, text=text, reply_markup=markup, parse_mode="HTML"
            )
        )
        if ok:
            sent += 1
        elif is_blk:
            blocked += 1
            mark_user_blocked(uid)
        await asyncio.sleep(BROADCAST_DELAY_SECONDS)
    return sent, blocked


async def run_broadcast(bot: Bot, admin_chat_id: int, draft: dict) -> None:
    global BROADCAST_RUNNING
    try:
        user_ids = get_active_user_ids()
        sent = 0
        blocked = 0
        failed = 0

        for uid in user_ids:
            if draft["mode"] == "text":
                factory = lambda u=uid: bot.send_message(chat_id=u, text=draft["text"])
            else:
                factory = lambda u=uid: bot.copy_message(
                    chat_id=u,
                    from_chat_id=draft["chat_id"],
                    message_id=draft["msg_id"],
                )
            ok, is_blk = await send_with_retry(factory)
            if ok:
                sent += 1
            elif is_blk:
                blocked += 1
                mark_user_blocked(uid)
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


# ===================== ГЛАВНОЕ МЕНЮ И РАЗДЕЛЫ =====================

def build_main_menu_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    series_cnt = sum(1 for v in catalog.values() if v["type"] == "series")
    movies_cnt = sum(1 for v in catalog.values() if v["type"] == "movie")
    subs_cnt = sum(1 for c in get_user_subscribed_codes(user_id) if c in catalog)

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🔎 Поиск по названию", callback_data="m:search"))
    builder.row(
        InlineKeyboardButton(text=f"📺 Сериалы ({series_cnt})", callback_data="m:cat:series:0"),
        InlineKeyboardButton(text=f"🎬 Фильмы ({movies_cnt})", callback_data="m:cat:movie:0"),
    )
    builder.row(
        InlineKeyboardButton(text="🆕 Новинки", callback_data="m:cat:new:0"),
        InlineKeyboardButton(text="🔥 Популярное", callback_data="m:top"),
    )
    builder.row(
        InlineKeyboardButton(text="🕒 Продолжить", callback_data="m:hist"),
        InlineKeyboardButton(text=f"🔔 Подписки ({subs_cnt})", callback_data="m:subs"),
    )
    builder.row(InlineKeyboardButton(text="🎲 Что посмотреть?", callback_data="m:rnd:"))
    if has_real_channel_url():
        builder.row(InlineKeyboardButton(text="📢 Наш канал-витрина", url=MAIN_CHANNEL_URL))

    text = (
        "🍿 <b>Главное меню кинотеатра</b>\n\n"
        f"В базе сейчас: <b>{series_cnt}</b> сериалов и <b>{movies_cnt}</b> фильмов.\n"
        "Выберите раздел ниже или просто напишите название фильма/сериала прямо в этот чат 🔎"
    )
    return text, builder.as_markup()


def build_search_help_view() -> tuple[str, InlineKeyboardMarkup]:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📺 Все сериалы", callback_data="m:cat:series:0"),
        InlineKeyboardButton(text="🎬 Все фильмы", callback_data="m:cat:movie:0"),
    )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    text = (
        "🔎 <b>Поиск по базе</b>\n\n"
        "Просто отправьте в чат название (или часть названия) нужного фильма, сериала или год выхода.\n\n"
        "<i>Например: «Фоллаут», «Матрица» или «2024».</i>"
    )
    return text, builder.as_markup()


def build_catalog_page_view(kind: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    if kind == "series":
        items = [(c, v) for c, v in catalog.items() if v["type"] == "series"]
        items.sort(key=lambda x: str(x[1].get("title") or x[0]).lower())
        header = "📺 <b>Каталог сериалов</b>"
        empty_msg = "Сериалов в каталоге пока нет."
    elif kind == "movie":
        items = [(c, v) for c, v in catalog.items() if v["type"] == "movie"]
        items.sort(key=lambda x: str(x[1].get("title") or x[0]).lower())
        header = "🎬 <b>Каталог фильмов</b>"
        empty_msg = "Фильмов в каталоге пока нет."
    else:
        items = list(reversed(list(catalog.items())))
        header = "🆕 <b>Новинки каталога</b>"
        empty_msg = "Каталог пока пуст."

    builder = InlineKeyboardBuilder()
    if not items:
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return f"{header}\n\n{empty_msg}", builder.as_markup()

    total_pages = max(1, (len(items) + CATALOG_PER_PAGE - 1) // CATALOG_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * CATALOG_PER_PAGE
    chunk = items[start : start + CATALOG_PER_PAGE]

    for code, item in chunk:
        icon = "🎬" if item["type"] == "movie" else "📺"
        extra = ""
        if item["type"] == "series":
            cnt = count_series_episodes(item)
            extra = f" · {cnt} сер."
        builder.row(
            InlineKeyboardButton(
                text=f"{icon} {format_title(code, item)}{extra}",
                callback_data=f"open:{code}",
            )
        )

    if total_pages > 1:
        prev_cb = f"m:cat:{kind}:{page - 1}" if page > 0 else "noop"
        next_cb = f"m:cat:{kind}:{page + 1}" if page < total_pages - 1 else "noop"
        builder.row(
            InlineKeyboardButton(text="⬅️" if page > 0 else "·", callback_data=prev_cb),
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton(text="➡️" if page < total_pages - 1 else "·", callback_data=next_cb),
        )

    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    text = f"{header} (всего: {len(items)})\n\nНажмите на нужный пункт:"
    return text, builder.as_markup()


def build_popular_view() -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    popular = [(c, cnt) for c, cnt in get_popular_codes(10) if c in catalog][:10]

    builder = InlineKeyboardBuilder()
    if not popular:
        builder.row(InlineKeyboardButton(text="🆕 Открыть новинки", callback_data="m:cat:new:0"))
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "🔥 <b>Популярное</b>\n\nСтатистика просмотров пока набирается.", builder.as_markup()

    for idx, (code, cnt) in enumerate(popular, start=1):
        item = catalog[code]
        icon = "🎬" if item["type"] == "movie" else "📺"
        builder.row(
            InlineKeyboardButton(
                text=f"{idx}. {icon} {format_title(code, item)} ({cnt})",
                callback_data=f"open:{code}",
            )
        )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    return "🔥 <b>Популярное у зрителей</b>\n\nВыберите фильм или сериал:", builder.as_markup()


def build_history_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    codes = [c for c in get_user_history_codes(user_id, 10) if c in catalog][:8]

    builder = InlineKeyboardBuilder()
    if not codes:
        builder.row(
            InlineKeyboardButton(text="📺 Сериалы", callback_data="m:cat:series:0"),
            InlineKeyboardButton(text="🎬 Фильмы", callback_data="m:cat:movie:0"),
        )
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return (
            "🕒 <b>Продолжить просмотр</b>\n\nВы ещё ничего не открывали из каталога.",
            builder.as_markup(),
        )

    for code in codes:
        item = catalog[code]
        icon = "🎬" if item["type"] == "movie" else "📺"
        builder.row(
            InlineKeyboardButton(
                text=f"{icon} {format_title(code, item)}",
                callback_data=f"open:{code}",
            )
        )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    return "🕒 <b>Недавно просмотренные</b>\n\nНажмите, чтобы продолжить:", builder.as_markup()


def build_my_subs_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    codes = [c for c in get_user_subscribed_codes(user_id) if c in catalog]

    builder = InlineKeyboardBuilder()
    if not codes:
        builder.row(InlineKeyboardButton(text="📺 Открыть сериалы", callback_data="m:cat:series:0"))
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return (
            "🔔 <b>Мои подписки</b>\n\n"
            "Вы пока не подписаны ни на один сериал.\n"
            "Откройте любой сериал и нажмите «🔔 Уведомить о новых сериях».",
            builder.as_markup(),
        )

    for code in codes[:15]:
        item = catalog[code]
        builder.row(
            InlineKeyboardButton(
                text=f"📺 {format_title(code, item)}",
                callback_data=f"open:{code}",
            )
        )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    return (
        f"🔔 <b>Мои подписки ({len(codes)})</b>\n\n"
        "При выходе новых серий бот сразу пришлёт вам уведомление:",
        builder.as_markup(),
    )


def build_random_view(exclude_code: str = "") -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    codes = list(catalog.keys())
    builder = InlineKeyboardBuilder()
    if not codes:
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "🎲 Каталог пока пуст.", builder.as_markup()

    pool = [c for c in codes if c != exclude_code] or codes
    code = random.choice(pool)
    item = catalog[code]

    icon = "🎬" if item["type"] == "movie" else "📺"
    kind_label = "Фильм" if item["type"] == "movie" else "Сериал"
    extra = ""
    if item["type"] == "series":
        extra = f"\nСерий в базе: {count_series_episodes(item)}"

    builder.row(InlineKeyboardButton(text="▶️ Смотреть", callback_data=f"open:{code}"))
    if len(codes) > 1:
        builder.row(InlineKeyboardButton(text="🎲 Другой вариант", callback_data=f"m:rnd:{code}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))

    text = (
        f"🎲 <b>Случайный выбор</b>\n\n"
        f"{icon} <b>{html.escape(format_title(code, item))}</b>\n"
        f"Категория: {kind_label}{extra}"
    )
    return text, builder.as_markup()


# ===================== КЛАВИАТУРЫ СЕРИАЛОВ =====================

def add_subscribe_and_home_buttons(builder: InlineKeyboardBuilder, user_id: int, code: str) -> None:
    sub_on = is_user_subscribed_series(user_id, code)
    sub_text = "🔕 Отписаться от новых серий" if sub_on else "🔔 Уведомить о новых сериях"
    builder.row(InlineKeyboardButton(text=sub_text, callback_data=f"sub:{code}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))


def build_voices_view(user_id: int, code: str, item: dict) -> tuple[str, InlineKeyboardMarkup]:
    voices = list(item.get("voices", {}).keys())
    title = html.escape(format_title(code, item))
    builder = InlineKeyboardBuilder()
    for vi, vname in enumerate(voices):
        ep_total = sum(len(eps) for eps in item["voices"][vname].values())
        builder.row(
            InlineKeyboardButton(text=f"🎙 {vname} ({ep_total} сер.)", callback_data=f"v:{code}:{vi}")
        )
    add_subscribe_and_home_buttons(builder, user_id, code)
    text = f"📺 <b>{title}</b>\n\nВыберите озвучку:"
    return text, builder.as_markup()


def build_seasons_view(
    user_id: int, code: str, item: dict, voice_idx: int
) -> tuple[str, InlineKeyboardMarkup]:
    voices = list(item.get("voices", {}).keys())
    vname = voices[voice_idx]
    seasons = sorted_season_keys(item["voices"][vname])
    title = html.escape(format_title(code, item))

    builder = InlineKeyboardBuilder()
    for si, sname in enumerate(seasons):
        cnt = len(item["voices"][vname][sname])
        builder.button(text=f"Сезон {sname} ({cnt} сер.)", callback_data=f"s:{code}:{voice_idx}:{si}:0")
    builder.adjust(2)

    if len(voices) > 1:
        builder.row(InlineKeyboardButton(text="⬅️ К озвучкам", callback_data=f"vv:{code}"))
    add_subscribe_and_home_buttons(builder, user_id, code)

    voice_line = f"\n🎙 Озвучка: {html.escape(vname)}" if len(voices) > 1 else ""
    text = f"📺 <b>{title}</b>{voice_line}\n\nВыберите сезон:"
    return text, builder.as_markup()


def build_episodes_keyboard(
    user_id: int, code: str, item: dict, voice_idx: int, season_idx: int, page: int
) -> InlineKeyboardMarkup:
    voices = list(item.get("voices", {}).keys())
    vname = voices[voice_idx]
    seasons = sorted_season_keys(item["voices"][vname])
    sname = seasons[season_idx]
    eps = item["voices"][vname][sname]
    watched = get_watched_ids(user_id, code)

    total_pages = max(1, (len(eps) + EPISODES_PER_PAGE - 1) // EPISODES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * EPISODES_PER_PAGE
    chunk = eps[start : start + EPISODES_PER_PAGE]

    builder = InlineKeyboardBuilder()
    for offset, msg_id in enumerate(chunk):
        ep_idx = start + offset
        mark = "✅ " if msg_id in watched else ""
        builder.button(
            text=f"{mark}Серия {ep_idx + 1}",
            callback_data=f"e:{code}:{voice_idx}:{season_idx}:{ep_idx}",
        )
    builder.adjust(3)

    if total_pages > 1:
        prev_cb = f"s:{code}:{voice_idx}:{season_idx}:{page - 1}" if page > 0 else "noop"
        next_cb = f"s:{code}:{voice_idx}:{season_idx}:{page + 1}" if page < total_pages - 1 else "noop"
        builder.row(
            InlineKeyboardButton(text="⬅️" if page > 0 else "·", callback_data=prev_cb),
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton(text="➡️" if page < total_pages - 1 else "·", callback_data=next_cb),
        )

    nav_btns: list[InlineKeyboardButton] = []
    if len(seasons) > 1:
        nav_btns.append(InlineKeyboardButton(text="⬅️ К сезонам", callback_data=f"vs:{code}:{voice_idx}"))
    if len(voices) > 1:
        nav_btns.append(InlineKeyboardButton(text="⬅️ К озвучкам", callback_data=f"vv:{code}"))
    if nav_btns:
        builder.row(*nav_btns)

    add_subscribe_and_home_buttons(builder, user_id, code)
    return builder.as_markup()


def build_episodes_view(
    user_id: int, code: str, item: dict, voice_idx: int, season_idx: int, page: int
) -> tuple[str, InlineKeyboardMarkup]:
    voices = list(item.get("voices", {}).keys())
    vname = voices[voice_idx]
    seasons = sorted_season_keys(item["voices"][vname])
    sname = seasons[season_idx]
    title = html.escape(format_title(code, item))

    info_lines = [f"📺 <b>{title}</b>"]
    if len(voices) > 1:
        info_lines.append(f"🎙 Озвучка: {html.escape(vname)}")
    if len(seasons) > 1:
        info_lines.append(f"📂 Сезон {html.escape(sname)}")
    info_lines.append(f"\nВыберите серию (видео удалится через {format_timer_text()}):")
    markup = build_episodes_keyboard(user_id, code, item, voice_idx, season_idx, page)
    return "\n".join(info_lines), markup


def build_next_episode_markup(
    code: str, item: dict, voice_idx: int, season_idx: int, ep_idx: int
) -> InlineKeyboardMarkup | None:
    voices = list(item.get("voices", {}).keys())
    vname = voices[voice_idx]
    seasons = sorted_season_keys(item["voices"][vname])
    sname = seasons[season_idx]
    eps = item["voices"][vname][sname]

    builder = InlineKeyboardBuilder()
    if ep_idx + 1 < len(eps):
        builder.button(
            text=f"▶️ Следующая серия ({ep_idx + 2})",
            callback_data=f"n:{code}:{voice_idx}:{season_idx}:{ep_idx + 1}",
        )
        return builder.as_markup()
    if season_idx + 1 < len(seasons):
        next_season = seasons[season_idx + 1]
        builder.button(
            text=f"▶️ Сезон {next_season} · Серия 1",
            callback_data=f"n:{code}:{voice_idx}:{season_idx + 1}:0",
        )
        return builder.as_markup()
    return None


async def send_series_entry(bot: Bot, chat_id: int, user_id: int, code: str) -> None:
    catalog = load_catalog()
    item = catalog.get(code)
    if not item or item["type"] != "series":
        await send_service_text(bot, chat_id, "Сериал не найден в базе.")
        return

    voices = list(item.get("voices", {}).keys())
    if not voices:
        await send_service_text(bot, chat_id, "В этом сериале пока нет добавленных серий.")
        return

    if len(voices) > 1:
        text, markup = build_voices_view(user_id, code, item)
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    seasons = sorted_season_keys(item["voices"][voices[0]])
    if len(seasons) > 1:
        text, markup = build_seasons_view(user_id, code, item, 0)
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    text, markup = build_episodes_view(user_id, code, item, 0, 0, 0)
    sent = await send_service_text(bot, chat_id, text, reply_markup=markup)
    active_menus[chat_id] = (sent.message_id, code, 0, 0)


async def send_movie_video(
    bot: Bot, chat_id: int, user_id: int, msg_id: int, stat_code: str, title: str | None = None
) -> bool:
    home_kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
    )
    try:
        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=msg_id,
            protect_content=True,
        )
        schedule_video_delete(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
        log_view(user_id, stat_code, msg_id)
        header = f"🎬 <b>{html.escape(title)}</b>\n" if title else ""
        await send_service_text(
            bot,
            chat_id,
            f"{header}Приятного просмотра! Видео автоматически удалится через {format_timer_text()}.",
            reply_markup=home_kb,
        )
        return True
    except TelegramBadRequest:
        await send_service_text(
            bot,
            chat_id,
            "Файл не найден в базе. Возможно, он был удалён.",
            reply_markup=home_kb,
        )
        return False


async def process_start_arg(bot: Bot, chat_id: int, user_id: int, arg: str) -> None:
    content_type, data = parse_start_arg(arg)
    if content_type == "invalid" or not data:
        home_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home")]]
        )
        await send_service_text(
            bot,
            chat_id,
            "Некорректная ссылка. Попробуйте найти фильм или сериал через меню.",
            reply_markup=home_kb,
        )
        return

    if content_type == "catalog_movie":
        code = data[0]
        item = load_catalog().get(code)
        if not item:
            await send_service_text(bot, chat_id, "Фильм не найден в базе.")
            return
        await send_movie_video(
            bot, chat_id, user_id, item["msg_id"], code, format_title(code, item)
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

    catalog = load_catalog()
    item = catalog.get(code)
    if not item or item["type"] != "series":
        await callback.answer("Сериал не найден.", show_alert=True)
        return

    voices = list(item.get("voices", {}).keys())
    if voice_idx >= len(voices):
        await callback.answer("Озвучка обновилась, откройте сериал заново.", show_alert=True)
        return
    vname = voices[voice_idx]
    seasons = sorted_season_keys(item["voices"][vname])
    if season_idx >= len(seasons):
        await callback.answer("Список сезонов обновился, откройте сериал заново.", show_alert=True)
        return
    sname = seasons[season_idx]
    eps = item["voices"][vname][sname]
    if ep_idx >= len(eps):
        await callback.answer("Список серий обновился, откройте сериал заново.", show_alert=True)
        return

    msg_id = eps[ep_idx]
    next_markup = build_next_episode_markup(code, item, voice_idx, season_idx, ep_idx)

    try:
        sent_video = await bot.copy_message(
            chat_id=chat_id,
            from_chat_id=STORAGE_CHANNEL_ID,
            message_id=msg_id,
            protect_content=True,
            reply_markup=next_markup,
        )
    except TelegramBadRequest:
        await callback.answer("Серия не найдена в базе.", show_alert=True)
        return

    schedule_video_delete(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
    mark_watched(user_id, code, msg_id)
    log_view(user_id, code, msg_id)
    await callback.answer(f"Серия {ep_idx + 1} отправлена! Удалится через {format_timer_text()}.")

    page = ep_idx // EPISODES_PER_PAGE
    if from_next_btn:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        info = active_menus.get(chat_id)
        if info and info[1] == code and info[2] == voice_idx and info[3] == season_idx:
            try:
                await bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=info[0],
                    reply_markup=build_episodes_keyboard(user_id, code, item, voice_idx, season_idx, page),
                )
            except TelegramBadRequest:
                pass
    else:
        try:
            await callback.message.edit_reply_markup(
                reply_markup=build_episodes_keyboard(user_id, code, item, voice_idx, season_idx, page)
            )
        except TelegramBadRequest:
            pass
        active_menus[chat_id] = (callback.message.message_id, code, voice_idx, season_idx)


# ===================== АДМИН-КОМАНДЫ =====================

def is_admin(message: Message) -> bool:
    return bool(message.from_user and message.from_user.id in ADMIN_IDS)


@router.message(Command("admin", "help"))
async def admin_help(message: Message) -> None:
    if not is_admin(message):
        return
    await message.answer(
        "<b>Команды администратора</b>\n\n"
        "• <code>/add код [s2] 10-14 [| Название | год]</code> — добавить серии (уведомляет подписчиков)\n"
        "• <code>/addv код | Озвучка | сезон | 10-14</code> — добавить серии в конкретную озвучку\n"
        "• <code>/addm код ID | Название | год</code> — добавить фильм в поиск и базу\n"
        "• <code>/title код Название | год</code> — задать или изменить название и год\n"
        "• <code>/fwd код [s2] [| Озвучка]</code> — режим импорта пересылкой видео из канала-базы\n"
        "• <code>/done</code> — завершить режим пересылки\n"
        "• <code>/info код</code> — подробности, озвучки, сезоны и все ID серий\n"
        "• <code>/list</code> — список всех фильмов и сериалов\n"
        "• <code>/del_ep код [s2] номер</code> — удалить одну серию (или <code>/del_ep код | Озвучка | сезон | номер</code>)\n"
        "• <code>/del код</code> — удалить фильм или сериал целиком\n"
        "• <code>/stats</code> — статистика пользователей и просмотров\n"
        "• <code>/broadcast текст</code> — рассылка (или ответьте <code>/broadcast</code> на любой пост)\n"
        "• <code>/backup</code> — получить резервные копии series.json и bot_state.db",
        parse_mode="HTML",
    )


@router.message(Command("add"))
async def admin_add_series(message: Message, command: CommandObject, bot: Bot) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer(
            "Формат: /add код [s2] ID_серий [| Название | год]\n"
            "Пример 1: /add fallout 10-17 | Фоллаут | 2024\n"
            "Пример 2 (2 сезон): /add fallout s2 18-25\n"
            "Пример 3 (дописать серии): /add fallout 30-31 35"
        )
        return

    pipe_parts = [p.strip() for p in command.args.split("|")]
    tokens = pipe_parts[0].split()
    if len(tokens) < 2:
        await message.answer("Укажите код и ID серий. Пример: /add fallout 10-17 | Фоллаут | 2024")
        return

    code = tokens[0].lower()
    if not CODE_RE.match(code):
        await message.answer("Код должен быть 1–32 символа: латиница (a-z), цифры, _ и -.")
        return

    title = pipe_parts[1] if len(pipe_parts) >= 2 and pipe_parts[1] else None
    year: int | None = None
    if len(pipe_parts) >= 3 and pipe_parts[2]:
        if pipe_parts[2].isdigit():
            year = int(pipe_parts[2])
        else:
            await message.answer("Год должен быть числом (например: 2024).")
            return

    rest = tokens[1:]
    if re.fullmatch(r"s\d+", rest[0].lower()) and len(rest) >= 2:
        season = str(int(rest[0][1:]))
        ep_raw = " ".join(rest[1:])
    else:
        season = "1"
        ep_raw = " ".join(rest)

    new_ids = parse_episode_tokens(ep_raw)
    if not new_ids:
        await message.answer("Не удалось распознать ID серий. Пример: 10-14 или 18 19 20")
        return

    catalog = load_catalog()
    voice = default_voice_for(catalog.get(code))
    ok, added, total_s, err_or_voice = add_episodes_to_catalog(
        code, voice, season, new_ids, title=title, year=year
    )
    if not ok:
        await message.answer(err_or_voice)
        return

    updated_item = load_catalog()[code]
    display_title = format_title(code, updated_item)

    username = await get_bot_username(bot)
    link = f"https://t.me/{username}?start={code}"
    notify_line = ""
    if added > 0:
        subs = get_series_subscribers(code)
        if subs:
            asyncio.create_task(notify_subscribers(bot, code, voice, season, added))
            notify_line = f"\n🔔 Отправляю уведомления подписчикам ({len(subs)})..."

    await message.answer(
        f"Готово! 📺 {display_title} [{code}]\n"
        f"Озвучка: {voice} · Сезон: {season}\n"
        f"Добавлено серий: {added} (в сезоне: {total_s})\n"
        f"Постоянная ссылка:\n{link}{notify_line}"
    )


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
    code = parts[0].lower()
    voice = parts[1]
    season_raw = parts[2].lower().lstrip("s")
    ep_raw = parts[3]

    if not CODE_RE.match(code):
        await message.answer("Код: 1–32 символа (латиница, цифры, _ и -).")
        return
    if not voice or len(voice) > 32:
        await message.answer("Название озвучки должно быть от 1 до 32 символов.")
        return
    if not season_raw.isdigit():
        await message.answer("Номер сезона должен быть числом (например, 1 или 2).")
        return
    season = str(int(season_raw))
    new_ids = parse_episode_tokens(ep_raw)
    if not new_ids:
        await message.answer("Не удалось распознать ID серий.")
        return

    ok, added, total_s, err = add_episodes_to_catalog(code, voice, season, new_ids)
    if not ok:
        await message.answer(err)
        return

    username = await get_bot_username(bot)
    link = f"https://t.me/{username}?start={code}"
    notify_line = ""
    if added > 0:
        subs = get_series_subscribers(code)
        if subs:
            asyncio.create_task(notify_subscribers(bot, code, voice, season, added))
            notify_line = f"\n🔔 Уведомляю подписчиков ({len(subs)})..."

    await message.answer(
        f"Готово! Сериал: {code}\n"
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
            "Пример: /addm matrix 15 | Матрица | 1999"
        )
        return

    parts = [p.strip() for p in command.args.split("|")]
    head = parts[0].split()
    if len(head) != 2 or not head[1].isdigit():
        await message.answer("В начале укажите код и числовой ID сообщения. Пример: /addm matrix 15 | Матрица | 1999")
        return

    code = head[0].lower()
    msg_id = int(head[1])
    if not CODE_RE.match(code):
        await message.answer("Код: 1–32 символа (латиница, цифры, _ и -).")
        return

    title = parts[1] if len(parts) >= 2 and parts[1] else code
    year = None
    if len(parts) >= 3 and parts[2].isdigit():
        year = int(parts[2])

    catalog = load_catalog()
    existing = catalog.get(code)
    if existing and existing["type"] == "series":
        await message.answer("Этот код уже занят сериалом.")
        return

    catalog[code] = {"type": "movie", "title": title, "year": year, "msg_id": msg_id}
    save_catalog(catalog)

    username = await get_bot_username(bot)
    link = f"https://t.me/{username}?start={code}"
    await message.answer(
        f"Фильм сохранён!\n"
        f"🎬 {format_title(code, catalog[code])} (ID: {msg_id})\n"
        f"Ссылка: {link}"
    )


@router.message(Command("title"))
async def admin_set_title(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: /title код Название | год(необяз.)\nПример: /title fallout Фоллаут | 2024")
        return

    parts = command.args.strip().split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Укажите код и название.")
        return

    code = parts[0].lower()
    meta = [p.strip() for p in parts[1].split("|")]
    title = meta[0]
    year = int(meta[1]) if len(meta) >= 2 and meta[1].isdigit() else None

    catalog = load_catalog()
    if code not in catalog:
        await message.answer(f"Запись «{code}» не найдена.")
        return

    catalog[code]["title"] = title
    if year is not None:
        catalog[code]["year"] = year
    elif len(meta) >= 2 and meta[1] == "":
        catalog[code]["year"] = None
    save_catalog(catalog)
    await message.answer(f"Обновлено: {format_title(code, catalog[code])} [{code}]")


@router.message(Command("fwd"))
async def admin_start_fwd(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer(
            "Формат: /fwd код [s2] [| Озвучка]\n"
            "Пример 1: /fwd serial1\n"
            "Пример 2: /fwd serial1 s2 | LostFilm\n"
            "После команды просто пересылайте нужные видео из канала-базы сюда."
        )
        return

    raw = command.args.strip()
    if "|" in raw:
        left, voice_part = raw.split("|", maxsplit=1)
        voice_override = voice_part.strip() or None
    else:
        left, voice_override = raw, None

    tokens = left.strip().split()
    code = tokens[0].lower()
    if not CODE_RE.match(code):
        await message.answer("Код: 1–32 символа (латиница, цифры, _ и -).")
        return

    season = "1"
    if len(tokens) >= 2 and re.fullmatch(r"s\d+", tokens[1].lower()):
        season = str(int(tokens[1][1:]))

    catalog = load_catalog()
    existing = catalog.get(code)
    if existing and existing["type"] == "movie":
        await message.answer("Этот код уже занят фильмом.")
        return

    voice = voice_override or default_voice_for(existing)
    ADMIN_FORWARD_STATE[message.from_user.id] = {
        "code": code,
        "voice": voice,
        "season": season,
        "added_ids": [],
    }

    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Готово (завершить)", callback_data="fwd_done")
    await message.answer(
        f"Режим пересылки включён для <b>{html.escape(code)}</b>\n"
        f"Озвучка: {html.escape(voice)} · Сезон: {html.escape(season)}\n\n"
        "Пересылайте сюда сообщения с сериями прямо из закрытого канала-базы. "
        "Когда закончите — нажмите кнопку ниже или отправьте /done.",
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
        f"Сериал: {code} ({state['voice']}, Сезон {state['season']})\n"
        f"Добавлено серий: {added_count}\n"
        f"Ссылка: {link}"
    )

    subs = get_series_subscribers(code) if added_count > 0 else []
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
    item = load_catalog().get(code)
    if not item:
        await message.answer(f"Запись «{code}» не найдена.")
        return

    username = await get_bot_username(bot)
    link = f"https://t.me/{username}?start={code}"
    if item["type"] == "movie":
        await message.answer(
            f"🎬 {format_title(code, item)} [код: {code}]\n"
            f"ID сообщения в базе: {item['msg_id']}\n"
            f"Ссылка: {link}"
        )
        return

    subs_cnt = len(get_series_subscribers(code))
    lines = [
        f"📺 {format_title(code, item)} [код: {code}]",
        f"Ссылка: {link}",
        f"Подписчиков на новые серии: {subs_cnt}",
    ]
    for vname, seasons in item.get("voices", {}).items():
        lines.append(f"\n🎙 Озвучка: {vname}")
        for sname in sorted_season_keys(seasons):
            eps = seasons[sname]
            pairs = ", ".join(f"{i}→{mid}" for i, mid in enumerate(eps, start=1))
            lines.append(f"  • Сезон {sname} ({len(eps)} сер.): {pairs}")
    await send_long_message(message, lines)


@router.message(Command("list"))
async def admin_list_series(message: Message, bot: Bot) -> None:
    if not is_admin(message):
        return
    catalog = load_catalog()
    if not catalog:
        await message.answer("База пока пуста. Добавьте сериал через /add или фильм через /addm.")
        return

    username = await get_bot_username(bot)
    lines = ["Каталог бота:"]
    for code, item in catalog.items():
        title = format_title(code, item)
        link = f"https://t.me/{username}?start={code}"
        if item["type"] == "movie":
            lines.append(f"🎬 {title} [{code}] (ID {item['msg_id']}) — {link}")
        else:
            cnt = count_series_episodes(item)
            v_cnt = len(item.get("voices", {}))
            v_info = f", озв.: {v_cnt}" if v_cnt > 1 else ""
            lines.append(f"📺 {title} [{code}] ({cnt} сер.{v_info}) — {link}")
    await send_long_message(message, lines)


@router.message(Command("del_ep"))
async def admin_del_episode(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer(
            "Формат: /del_ep код [s2] номер_серии\n"
            "Или с озвучкой: /del_ep код | Озвучка | сезон | номер_серии"
        )
        return

    raw = command.args.strip()
    catalog = load_catalog()

    if "|" in raw:
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) != 4 or not parts[3].isdigit():
            await message.answer("Формат: /del_ep код | Озвучка | сезон | номер_серии")
            return
        code = parts[0].lower()
        voice = parts[1]
        season = parts[2].lower().lstrip("s")
        ep_num = int(parts[3])
    else:
        tokens = raw.split()
        if len(tokens) == 2 and tokens[1].isdigit():
            code = tokens[0].lower()
            season = "1"
            ep_num = int(tokens[1])
        elif len(tokens) == 3 and re.fullmatch(r"s\d+", tokens[1].lower()) and tokens[2].isdigit():
            code = tokens[0].lower()
            season = str(int(tokens[1][1:]))
            ep_num = int(tokens[2])
        else:
            await message.answer("Пример: /del_ep serial1 5 или /del_ep serial1 s2 3")
            return
        voice = default_voice_for(catalog.get(code))

    item = catalog.get(code)
    if not item or item["type"] != "series":
        await message.answer(f"Сериал «{code}» не найден.")
        return

    seasons = item.get("voices", {}).get(voice)
    if not seasons or season not in seasons:
        await message.answer(f"Не найдены озвучка «{voice}» или сезон «{season}».")
        return

    eps = seasons[season]
    if ep_num < 1 or ep_num > len(eps):
        await message.answer(f"В сезоне {season} всего {len(eps)} сер. Укажите номер от 1 до {len(eps)}.")
        return

    removed_id = eps.pop(ep_num - 1)
    if not eps:
        del seasons[season]
    if not seasons:
        del item["voices"][voice]

    save_catalog(catalog)
    await message.answer(
        f"Удалена серия #{ep_num} (ID {removed_id}) из {code} ({voice}, Сезон {season})."
    )


@router.message(Command("del"))
async def admin_del_item(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Формат: /del код")
        return

    code = command.args.strip().lower()
    catalog = load_catalog()
    if code not in catalog:
        await message.answer(f"Запись «{code}» не найдена.")
        return

    del catalog[code]
    save_catalog(catalog)
    remove_series_subscriptions(code)
    await message.answer(f"Запись «{code}» удалена из базы.")


@router.message(Command("stats"))
async def admin_stats(message: Message) -> None:
    if not is_admin(message):
        return
    conn = get_db()
    now = time.time()

    total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    active_users = conn.execute("SELECT COUNT(*) FROM users WHERE is_blocked = 0").fetchone()[0]
    blocked_users = total_users - active_users
    views_24h = conn.execute("SELECT COUNT(*) FROM views WHERE viewed_at >= ?", (now - 86400,)).fetchone()[0]
    views_7d = conn.execute("SELECT COUNT(*) FROM views WHERE viewed_at >= ?", (now - 7 * 86400,)).fetchone()[0]
    views_all = conn.execute("SELECT COUNT(*) FROM views").fetchone()[0]
    pending_dels = conn.execute("SELECT COUNT(*) FROM delete_queue").fetchone()[0]
    total_subs = conn.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0]
    top_rows = conn.execute(
        "SELECT code, COUNT(*) AS cnt FROM views GROUP BY code ORDER BY cnt DESC LIMIT 10"
    ).fetchall()

    catalog = load_catalog()
    lines = [
        "📊 Статистика бота:",
        f"• Пользователей всего: {total_users} (активных: {active_users}, заблокировали: {blocked_users})",
        f"• Просмотров: {views_24h} за 24 ч. | {views_7d} за 7 дн. | {views_all} всего",
        f"• Подписок на сериалы: {total_subs}",
        f"• Видео ждут автоудаления: {pending_dels}",
        f"• Записей в каталоге: {len(catalog)}",
    ]
    if top_rows:
        lines.append("\n🔥 Топ-10 популярных:")
        for i, (code, cnt) in enumerate(top_rows, start=1):
            label = format_title(code, catalog[code]) if code in catalog else code
            lines.append(f"{i}. {label} — {cnt} просм.")
    await message.answer("\n".join(lines))


@router.message(Command("broadcast"))
async def admin_broadcast(message: Message, command: CommandObject) -> None:
    if not is_admin(message):
        return
    if BROADCAST_RUNNING:
        await message.answer("Предыдущая рассылка ещё идёт. Дождитесь завершения.")
        return

    user_count = len(get_active_user_ids())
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
            "• Или ответьте командой /broadcast на любой готовый пост (с фото, видео и форматированием)."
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

    if DB_PATH.exists():
        await message.answer_document(
            FSInputFile(DB_PATH, filename="series.json"),
            caption="Резервная копия каталога (series.json)",
        )
        sent_any = True

    if SQLITE_PATH.exists():
        tmp_db = DATA_DIR / "bot_state_backup.db"
        try:
            src = get_db()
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


# ===================== ОБРАБОТЧИК ПЕРЕСЫЛКИ ДЛЯ АДМИНА =====================

@router.message(
    F.from_user.id.in_(ADMIN_IDS),
    lambda m: m.from_user is not None and m.from_user.id in ADMIN_FORWARD_STATE,
)
async def admin_forward_receiver(message: Message) -> None:
    admin_id = message.from_user.id
    state = ADMIN_FORWARD_STATE[admin_id]
    fwd = extract_forwarded_channel_msg(message)
    if not fwd:
        await message.answer(
            "Перешлите именно сообщение из канала-базы. Чтобы закончить — нажмите /done."
        )
        return

    fwd_chat_id, fwd_msg_id = fwd
    if fwd_chat_id != STORAGE_CHANNEL_ID:
        await message.answer(
            f"Сообщение переслано не из канала-базы!\n"
            f"ID пересланного канала: {fwd_chat_id}\n"
            f"Ожидается STORAGE_CHANNEL_ID: {STORAGE_CHANNEL_ID}"
        )
        return

    ok, added, total_s, err = add_episodes_to_catalog(
        state["code"], state["voice"], state["season"], [fwd_msg_id]
    )
    if not ok:
        await message.answer(err)
        return

    if added > 0:
        state["added_ids"].append(fwd_msg_id)
        await message.answer(
            f"➕ Добавлено: Серия #{total_s} (ID {fwd_msg_id}) → {state['code']} "
            f"[{state['voice']}, Сезон {state['season']}]"
        )
    else:
        await message.answer(f"ℹ️ ID {fwd_msg_id} уже есть в этом сезоне, пропущено.")


# ===================== CALLBACK-ОБРАБОТЧИКИ МЕНЮ =====================

async def edit_menu_message(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    if not isinstance(callback.message, Message):
        return
    active_menus.pop(callback.message.chat.id, None)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data == "m:home")
async def cb_menu_home(callback: CallbackQuery) -> None:
    upsert_user(callback.from_user)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = build_main_menu_view(callback.from_user.id)
    await edit_menu_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data == "m:search")
async def cb_menu_search(callback: CallbackQuery) -> None:
    upsert_user(callback.from_user)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = build_search_help_view()
    await edit_menu_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith("m:cat:"))
async def cb_menu_catalog(callback: CallbackQuery) -> None:
    upsert_user(callback.from_user)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 4 or not parts[3].isdigit():
        await callback.answer()
        return
    kind, page = parts[2], int(parts[3])
    text, markup = build_catalog_page_view(kind, page)
    await edit_menu_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data == "m:top")
async def cb_menu_top(callback: CallbackQuery) -> None:
    upsert_user(callback.from_user)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = build_popular_view()
    await edit_menu_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data == "m:hist")
async def cb_menu_hist(callback: CallbackQuery) -> None:
    upsert_user(callback.from_user)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = build_history_view(callback.from_user.id)
    await edit_menu_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data == "m:subs")
async def cb_menu_subs(callback: CallbackQuery) -> None:
    upsert_user(callback.from_user)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    text, markup = build_my_subs_view(callback.from_user.id)
    await edit_menu_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith("m:rnd:"))
async def cb_menu_random(callback: CallbackQuery) -> None:
    upsert_user(callback.from_user)
    if not check_cooldown(callback.from_user.id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    exclude_code = (callback.data or "").split(":", maxsplit=2)[2]
    text, markup = build_random_view(exclude_code)
    await edit_menu_message(callback, text, markup)
    await callback.answer()


# ===================== CALLBACK-ОБРАБОТЧИКИ КОНТЕНТА И АДМИНКИ =====================

@router.callback_query(F.data == "chk_sub")
async def cb_check_sub(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message):
        return
    user_id = callback.from_user.id
    upsert_user(callback.from_user)
    if not check_cooldown(user_id, 0.8):
        await callback.answer("Подождите секунду ⏳")
        return

    if not await is_subscribed(bot, user_id):
        await callback.answer("Подписка не найдена. Подпишитесь и нажмите ещё раз.", show_alert=True)
        return

    await callback.answer("Подписка подтверждена! ✅")
    chat_id = callback.message.chat.id
    saved_arg = pop_pending_start(user_id)
    await clear_old_messages(bot, chat_id)
    if saved_arg:
        await process_start_arg(bot, chat_id, user_id, saved_arg)
    else:
        text, markup = build_main_menu_view(user_id)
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
    admin_id = callback.from_user.id
    info = PENDING_NOTIFY.pop(admin_id, None)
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
    await callback.message.answer(
        f"🔔 Уведомления отправлены: {sent} (заблокировали бота: {blocked})."
    )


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
    upsert_user(callback.from_user)

    code = callback.data.split(":", maxsplit=1)[1]
    catalog = load_catalog()
    item = catalog.get(code)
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
            bot, chat_id, user_id, item["msg_id"], code, format_title(code, item)
        )
    else:
        await send_series_entry(bot, chat_id, user_id, code)


@router.callback_query(F.data.startswith("vv:"))
async def cb_back_voices(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return
    code = callback.data.split(":", maxsplit=1)[1]
    item = load_catalog().get(code)
    if not item or item["type"] != "series":
        await callback.answer("Сериал не найден.", show_alert=True)
        return
    text, markup = build_voices_view(user_id, code, item)
    await edit_menu_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith("v:"))
async def cb_select_voice(callback: CallbackQuery) -> None:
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
    item = load_catalog().get(code)
    if not item or item["type"] != "series":
        await callback.answer("Сериал не найден.", show_alert=True)
        return
    voices = list(item.get("voices", {}).keys())
    if vi >= len(voices):
        await callback.answer("Озвучки обновились, откройте сериал заново.", show_alert=True)
        return

    seasons = sorted_season_keys(item["voices"][voices[vi]])
    if len(seasons) > 1:
        active_menus.pop(callback.message.chat.id, None)
        text, markup = build_seasons_view(user_id, code, item, vi)
    else:
        text, markup = build_episodes_view(user_id, code, item, vi, 0, 0)
        active_menus[callback.message.chat.id] = (callback.message.message_id, code, vi, 0)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("vs:"))
async def cb_back_seasons(callback: CallbackQuery) -> None:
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
    item = load_catalog().get(code)
    if not item or item["type"] != "series":
        await callback.answer("Сериал не найден.", show_alert=True)
        return
    text, markup = build_seasons_view(user_id, code, item, vi)
    await edit_menu_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data.startswith("s:"))
async def cb_select_season_page(callback: CallbackQuery) -> None:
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
    item = load_catalog().get(code)
    if not item or item["type"] != "series":
        await callback.answer("Сериал не найден.", show_alert=True)
        return
    voices = list(item.get("voices", {}).keys())
    if vi >= len(voices):
        await callback.answer("Озвучки обновились.", show_alert=True)
        return
    seasons = sorted_season_keys(item["voices"][voices[vi]])
    if si >= len(seasons):
        await callback.answer("Сезоны обновились.", show_alert=True)
        return

    text, markup = build_episodes_view(user_id, code, item, vi, si, pg)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    active_menus[callback.message.chat.id] = (callback.message.message_id, code, vi, si)
    await callback.answer()


@router.callback_query(F.data.startswith("e:"))
async def cb_episode_from_menu(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.data:
        return
    upsert_user(callback.from_user)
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
    upsert_user(callback.from_user)
    parts = callback.data.split(":")
    if len(parts) != 5 or not all(p.isdigit() for p in parts[2:]):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    await send_series_episode(
        callback, bot, parts[1], int(parts[2]), int(parts[3]), int(parts[4]), from_next_btn=True
    )


@router.callback_query(F.data.startswith("sub:"))
async def cb_toggle_sub(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    upsert_user(callback.from_user)
    if not check_cooldown(user_id, NAV_COOLDOWN_SECONDS):
        await callback.answer()
        return

    code = callback.data.split(":", maxsplit=1)[1]
    if code not in load_catalog():
        await callback.answer("Сериал не найден.", show_alert=True)
        return

    now_sub = toggle_series_subscription(user_id, code)
    if callback.message.reply_markup:
        rows = callback.message.reply_markup.inline_keyboard
        new_rows = []
        for row in rows:
            new_row = []
            for btn in row:
                if btn.callback_data == f"sub:{code}":
                    new_text = "🔕 Отписаться от новых серий" if now_sub else "🔔 Уведомить о новых сериях"
                    new_row.append(btn.model_copy(update={"text": new_text}))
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
        await callback.answer("Вы подписались на уведомления о новых сериях! 🔔")
    else:
        await callback.answer("Уведомления отключены. 🔕")


@router.callback_query(F.data.startswith("ep_"))
async def cb_legacy_episode(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return
    user_id = callback.from_user.id
    upsert_user(callback.from_user)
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
        schedule_video_delete(chat_id, sent_video.message_id, DELETE_AFTER_SECONDS)
        log_view(user_id, f"ep_{msg_id}", msg_id)
        await callback.answer(f"Серия отправлена! Удалится через {format_timer_text()}.")
    except TelegramBadRequest:
        await callback.answer("Серия не найдена в базе.", show_alert=True)


# ===================== ПОЛЬЗОВАТЕЛЬСКИЕ КОМАНДЫ И ПОИСК =====================

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, bot: Bot) -> None:
    upsert_user(message.from_user)
    chat_id = message.chat.id
    user_id = message.from_user.id

    await clear_old_messages(bot, chat_id)
    track_service_message(chat_id, message.message_id)

    args = command.args
    if not args:
        text, markup = build_main_menu_view(user_id)
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    if not await is_subscribed(bot, user_id):
        await send_subscribe_prompt(bot, chat_id, user_id, args)
        return

    await process_start_arg(bot, chat_id, user_id, args)


@router.message(Command("menu"))
async def cmd_menu(message: Message, bot: Bot) -> None:
    upsert_user(message.from_user)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    track_service_message(chat_id, message.message_id)
    text, markup = build_main_menu_view(message.from_user.id)
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("catalog"))
async def cmd_catalog(message: Message, bot: Bot) -> None:
    upsert_user(message.from_user)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    track_service_message(chat_id, message.message_id)
    text, markup = build_catalog_page_view("new", 0)
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("search"))
async def cmd_search(message: Message, bot: Bot) -> None:
    upsert_user(message.from_user)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    track_service_message(chat_id, message.message_id)
    text, markup = build_search_help_view()
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message(Command("subs"))
async def cmd_subs(message: Message, bot: Bot) -> None:
    upsert_user(message.from_user)
    chat_id = message.chat.id
    await clear_old_messages(bot, chat_id)
    track_service_message(chat_id, message.message_id)
    text, markup = build_my_subs_view(message.from_user.id)
    await send_service_text(bot, chat_id, text, reply_markup=markup)


@router.message()
async def handle_search_and_other(message: Message, bot: Bot) -> None:
    upsert_user(message.from_user)
    chat_id = message.chat.id

    await clear_old_messages(bot, chat_id)
    track_service_message(chat_id, message.message_id)

    query = (message.text or "").strip()
    if len(query) < 2 or query.startswith("/"):
        text, markup = build_main_menu_view(message.from_user.id)
        await send_service_text(bot, chat_id, text, reply_markup=markup)
        return

    q_low = query.lower()
    catalog = load_catalog()
    matches: list[tuple[int, str, dict]] = []
    for code, item in catalog.items():
        title_low = str(item.get("title") or "").lower()
        year_str = str(item.get("year") or "")
        if title_low == q_low or code == q_low:
            score = 0
        elif title_low.startswith(q_low) or code.startswith(q_low):
            score = 1
        elif q_low in title_low or q_low in code or (year_str and q_low == year_str):
            score = 2
        else:
            continue
        matches.append((score, code, item))

    matches.sort(key=lambda x: (x[0], str(x[2].get("title") or x[1]).lower()))
    matches = matches[:10]

    if not matches:
        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(text="📺 Все сериалы", callback_data="m:cat:series:0"),
            InlineKeyboardButton(text="🎬 Все фильмы", callback_data="m:cat:movie:0"),
        )
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        await send_service_text(
            bot,
            chat_id,
            f"По запросу «{html.escape(query)}» ничего не найдено.\n"
            "Попробуйте написать часть названия или откройте каталог:",
            reply_markup=builder.as_markup(),
        )
        return

    builder = InlineKeyboardBuilder()
    for _, code, item in matches:
        icon = "🎬" if item["type"] == "movie" else "📺"
        builder.row(
            InlineKeyboardButton(
                text=f"{icon} {format_title(code, item)}",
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

    init_sqlite()
    load_catalog()

    bot = Bot(token=BOT_TOKEN)
    await get_bot_username(bot)

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="🏠 Главное меню"),
            BotCommand(command="catalog", description="🆕 Каталог и новинки"),
            BotCommand(command="search", description="🔎 Поиск фильма или сериала"),
            BotCommand(command="subs", description="🔔 Мои подписки"),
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
        if db is not None:
            db.close()


if __name__ == "__main__":
    asyncio.run(main())