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