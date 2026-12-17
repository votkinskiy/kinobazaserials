import asyncio
import copy
import html
import json
import logging
import os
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
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message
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

# Оперативные состояния в памяти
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


def is_user_subscribed_series(user_id: int, code: str) -> bool:
    row = get_db().execute(
        "SELECT 1 FROM subscriptions WHERE user_id = ? AND code = ?",
        (user_id, code),
    ).fetchone()
    return row is not None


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