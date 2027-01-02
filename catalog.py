import copy
import html
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "series.json"
SQLITE_PATH = DATA_DIR / "bot_state.db"

DEFAULT_VOICE = "Основная"
CODE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
EPISODES_PER_PAGE = 15
CATALOG_PER_PAGE = 8
REVIEWS_PER_PAGE = 5
ADMIN_TODAY_PER_PAGE = 12
TRACKER_PER_PAGE = 10

WEEKDAY_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
WEEKDAY_MAP: dict[str, int] = {
    "пн": 0, "пон": 0, "понедельник": 0, "mon": 0, "monday": 0,
    "вт": 1, "вто": 1, "вторник": 1, "tue": 1, "tuesday": 1,
    "ср": 2, "сре": 2, "среда": 2, "wed": 2, "wednesday": 2,
    "чт": 3, "чет": 3, "четверг": 3, "thu": 3, "thursday": 3,
    "пт": 4, "пят": 4, "пятница": 4, "fri": 4, "friday": 4,
    "сб": 5, "суб": 5, "суббота": 5, "sat": 5, "saturday": 5,
    "вс": 6, "вос": 6, "воскр": 6, "воскресенье": 6, "sun": 6, "sunday": 6,
}

ACHIEVEMENTS: dict[str, tuple[str, str, str]] = {
    "night": ("🦉", "Ночной зритель", "Посмотрел кино после полуночи (00:00–05:00)"),
    "marathon": ("🔥", "Марафонец", "Посмотрел 5 и более видео за один день"),
    "pioneer": ("⚡", "Первооткрыватель", "Открыл новинку в числе первых 10 зрителей"),
    "patron": ("☕", "Меценат", "Поддержал развитие проекта донатом или VIP"),
}

db: sqlite3.Connection | None = None
CATALOG_CACHE: dict[str, dict] = {}


def get_webapp_url(override: str | None = None) -> str | None:
    url = (override if override is not None else os.getenv("WEBAPP_URL", "")).strip()
    return url or None


def make_app_button(
    text: str = "🍿 Вернуться в приложение", webapp_url: str | None = None
) -> InlineKeyboardButton:
    url = get_webapp_url(webapp_url)
    if url:
        return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))
    return InlineKeyboardButton(text=text, callback_data="m:home")


def build_return_app_markup(
    text: str = "🍿 Вернуться в приложение", webapp_url: str | None = None
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[make_app_button(text, webapp_url)]])


# ===================== SQLITE =====================

def init_sqlite() -> sqlite3.Connection:
    global db
    conn = sqlite3.connect(SQLITE_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL,
            is_blocked INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS vip_users (
            user_id INTEGER PRIMARY KEY,
            vip_until REAL NOT NULL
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
        CREATE TABLE IF NOT EXISTS favorites (
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (user_id, code)
        );
        CREATE TABLE IF NOT EXISTS ratings (
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            vote INTEGER NOT NULL,
            PRIMARY KEY (user_id, code)
        );
        CREATE TABLE IF NOT EXISTS achievements (
            user_id INTEGER NOT NULL,
            ach_id TEXT NOT NULL,
            unlocked_at REAL NOT NULL,
            PRIMARY KEY (user_id, ach_id)
        );
        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_reviews_code_status ON reviews (code, status);
        CREATE TABLE IF NOT EXISTS match_sessions (
            session_id TEXT PRIMARY KEY,
            creator_id INTEGER NOT NULL,
            partner_id INTEGER,
            status TEXT NOT NULL DEFAULT 'waiting',
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS match_votes (
            session_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            vote INTEGER NOT NULL,
            PRIMARY KEY (session_id, user_id, code)
        );
        CREATE TABLE IF NOT EXISTS series_tracker (
            code TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            ext_id TEXT,
            ext_title TEXT,
            ext_year TEXT,
            schedule_days TEXT,
            auto_note TEXT,
            last_checked REAL NOT NULL DEFAULT 0,
            last_notified_season INTEGER NOT NULL DEFAULT 0,
            last_notified_ep INTEGER NOT NULL DEFAULT 0,
            last_notified_date TEXT,
            snooze_until REAL NOT NULL DEFAULT 0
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
        CREATE TABLE IF NOT EXISTS release_notified (
            code TEXT PRIMARY KEY,
            notified_at REAL NOT NULL
        );

        """
    )
    conn.commit()
    db = conn
    return conn


def close_sqlite() -> None:
    global db
    if db is not None:
        db.close()
        db = None


def get_db() -> sqlite3.Connection:
    if db is None:
        return init_sqlite()
    return db


def get_setting(key: str) -> str | None:
    row = get_db().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(key: str, value: str | None) -> None:
    conn = get_db()
    if value is None:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
    else:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
    conn.commit()


def is_auto_release_notify_enabled() -> bool:
    return get_setting("auto_release_notify") != "0"


def is_release_notified(code: str) -> bool:
    return (
        get_db()
        .execute("SELECT 1 FROM release_notified WHERE code = ?", (code.lower(),))
        .fetchone()
        is not None
    )


def mark_release_notified(code: str) -> None:
    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO release_notified (code, notified_at) VALUES (?, ?)",
        (code.lower(), time.time()),
    )
    conn.commit()


def clear_release_notified(code: str) -> None:
    conn = get_db()
    conn.execute("DELETE FROM release_notified WHERE code = ?", (code.lower(),))
    conn.commit()


# --- Канал для проверки подписки ---

def get_required_channel(
    default_id: int | str | None = None,
    default_url: str | None = None,
) -> tuple[int | str | None, str | None]:
    raw_id = get_setting("required_channel_id")
    raw_url = get_setting("required_channel_url")
    if raw_id is not None:
        cleaned = raw_id.strip()
        if not cleaned or cleaned.lower() == "off":
            return None, None
        cid: int | str = int(cleaned) if re.fullmatch(r"-?\d+", cleaned) else cleaned
        url = (raw_url or "").strip() or ((default_url or "").strip() or None)
        return cid, url
    if default_id is None:
        return None, None
    return default_id, ((default_url or "").strip() or None)


def set_required_channel(
    channel_id: int | str | None, channel_url: str | None = None
) -> None:
    if channel_id is None:
        set_setting("required_channel_id", "off")
        set_setting("required_channel_url", None)
        return
    set_setting("required_channel_id", str(channel_id).strip())
    set_setting("required_channel_url", (channel_url or "").strip() or None)


# --- VIP-подписка ---

def get_vip_until(user_id: int) -> float | None:
    row = get_db().execute("SELECT vip_until FROM vip_users WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        return None
    until_ts = float(row[0])
    return until_ts if until_ts > time.time() else None


def is_vip(user_id: int) -> bool:
    return get_vip_until(user_id) is not None


def grant_vip(user_id: int, days: int = 30) -> float:
    now = time.time()
    current = get_vip_until(user_id)
    base = current if (current and current > now) else now
    new_until = base + max(1, days) * 86400
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO vip_users (user_id, vip_until) VALUES (?, ?)", (user_id, new_until))
    conn.commit()
    return new_until


def revoke_vip(user_id: int) -> None:
    conn = get_db()
    conn.execute("DELETE FROM vip_users WHERE user_id = ?", (user_id,))
    conn.commit()


def get_vip_count() -> int:
    return get_db().execute("SELECT COUNT(*) FROM vip_users WHERE vip_until > ?", (time.time(),)).fetchone()[0]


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


def touch_user_from_dict(tg_user: dict | None) -> None:
    if not tg_user or "id" not in tg_user:
        return
    conn = get_db()
    now = time.time()
    conn.execute(
        """
        INSERT INTO users (user_id, username, first_name, first_seen, last_seen, is_blocked)
        VALUES (?, ?, ?, ?, ?, 0)
        ON CONFLICT(user_id) DO UPDATE SET
            username = COALESCE(excluded.username, users.username),
            first_name = COALESCE(excluded.first_name, users.first_name),
            last_seen = excluded.last_seen,
            is_blocked = 0
        """,
        (int(tg_user["id"]), tg_user.get("username"), tg_user.get("first_name"), now, now),
    )
    conn.commit()


def get_user_name(user_id: int) -> str:
    row = get_db().execute("SELECT first_name FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if (row and row[0]) else "Зритель"


def mark_user_blocked(user_id: int) -> None:
    conn = get_db()
    conn.execute("UPDATE users SET is_blocked = 1 WHERE user_id = ?", (user_id,))
    conn.commit()


def get_active_user_ids() -> list[int]:
    rows = get_db().execute("SELECT user_id FROM users WHERE is_blocked = 0").fetchall()
    return [r[0] for r in rows]


def get_users_stats() -> tuple[int, int]:
    conn = get_db()
    total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    active_24h = conn.execute("SELECT COUNT(*) FROM users WHERE last_seen >= ?", (time.time() - 86400,)).fetchone()[0]
    return total, active_24h


def build_admin_online_view(online_minutes: int = 5) -> tuple[str, InlineKeyboardMarkup]:
    conn = get_db()
    now = time.time()
    online_since = now - online_minutes * 60
    today_ts = get_today_start_ts()

    total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    active = conn.execute("SELECT COUNT(*) FROM users WHERE is_blocked = 0").fetchone()[0]
    blocked = total - active
    new_today = conn.execute("SELECT COUNT(*) FROM users WHERE first_seen >= ?", (today_ts,)).fetchone()[0]
    active_24h = conn.execute("SELECT COUNT(*) FROM users WHERE last_seen >= ?", (now - 86400,)).fetchone()[0]
    vip_cnt = get_vip_count()
    online_rows = conn.execute(
        """
        SELECT user_id, COALESCE(first_name, 'Зритель'), username, last_seen
        FROM users
        WHERE last_seen >= ?
        ORDER BY last_seen DESC
        LIMIT 25
        """,
        (online_since,),
    ).fetchall()

    lines = [
        "🟢 <b>Онлайн и подписчики бота</b>\n",
        f"👥 Всего подписчиков: <b>{total}</b>",
        f"✅ Активных: <b>{active}</b> · 🚫 Заблокировали: <b>{blocked}</b>",
        f"👑 Активных VIP: <b>{vip_cnt}</b>",
        f"🆕 Новых сегодня: <b>+{new_today}</b>",
        f"📅 Активных за 24 ч.: <b>{active_24h}</b>\n",
        f"🟢 <b>Сейчас онлайн (за {online_minutes} мин.): {len(online_rows)}</b>",
    ]

    if online_rows:
        for uid, fname, uname, last_seen in online_rows:
            uname_s = f" (@{html.escape(uname)})" if uname else ""
            vip_mark = " 👑" if is_vip(uid) else ""
            u_link = f"<a href=\"tg://user?id={uid}\">{html.escape(fname)}</a>{uname_s}{vip_mark}"
            ago = max(0, int(now - last_seen))
            ago_s = f"{ago} сек. назад" if ago < 60 else f"{ago // 60} мин. назад"
            lines.append(f"• {u_link} — <i>{ago_s}</i>")
    else:
        lines.append("<i>Никого нет в сети прямо сейчас.</i>")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:online")],
            [InlineKeyboardButton(text="📊 Просмотры за сегодня", callback_data="adm:today:users:0")],
        ]
    )
    return "\n".join(lines), kb


def mark_watched(user_id: int, code: str, msg_id: int) -> None:
    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO watched (user_id, code, msg_id, watched_at) VALUES (?, ?, ?, ?)",
        (user_id, code, msg_id, time.time()),
    )
    conn.commit()


def get_watched_ids(user_id: int, code: str) -> set[int]:
    rows = get_db().execute("SELECT msg_id FROM watched WHERE user_id = ? AND code = ?", (user_id, code)).fetchall()
    return {r[0] for r in rows}


def log_view(user_id: int, code: str, msg_id: int) -> None:
    conn = get_db()
    conn.execute("INSERT INTO views (user_id, code, msg_id, viewed_at) VALUES (?, ?, ?, ?)", (user_id, code, msg_id, time.time()))
    conn.commit()


def get_last_viewed_msg_id(user_id: int, code: str) -> int | None:
    row = get_db().execute(
        "SELECT msg_id FROM views WHERE user_id = ? AND code = ? ORDER BY viewed_at DESC LIMIT 1",
        (user_id, code),
    ).fetchone()
    return row[0] if row else None


def get_user_history_codes(user_id: int, limit: int = 10) -> list[str]:
    rows = get_db().execute(
        "SELECT code, MAX(viewed_at) AS last_v FROM views WHERE user_id = ? GROUP BY code ORDER BY last_v DESC LIMIT ?",
        (user_id, limit * 2),
    ).fetchall()
    return [r[0] for r in rows]


def is_user_subscribed_series(user_id: int, code: str) -> bool:
    return get_db().execute("SELECT 1 FROM subscriptions WHERE user_id = ? AND code = ?", (user_id, code)).fetchone() is not None


def get_user_subscribed_codes(user_id: int) -> list[str]:
    rows = get_db().execute("SELECT code FROM subscriptions WHERE user_id = ? ORDER BY created_at DESC", (user_id,)).fetchall()
    return [r[0] for r in rows]


def toggle_series_subscription(user_id: int, code: str) -> bool:
    conn = get_db()
    if is_user_subscribed_series(user_id, code):
        conn.execute("DELETE FROM subscriptions WHERE user_id = ? AND code = ?", (user_id, code))
        conn.commit()
        return False
    conn.execute("INSERT INTO subscriptions (user_id, code, created_at) VALUES (?, ?, ?)", (user_id, code, time.time()))
    conn.commit()
    return True


def get_series_subscribers(code: str) -> list[int]:
    rows = get_db().execute(
        "SELECT s.user_id FROM subscriptions s LEFT JOIN users u ON u.user_id = s.user_id WHERE s.code = ? AND COALESCE(u.is_blocked, 0) = 0",
        (code,),
    ).fetchall()
    return [r[0] for r in rows]


def remove_series_subscriptions(code: str) -> None:
    conn = get_db()
    for tbl in ("subscriptions", "favorites", "ratings", "reviews", "series_tracker", "release_notified"):
        conn.execute(f"DELETE FROM {tbl} WHERE code = ?", (code,))
    conn.commit()


def is_favorite(user_id: int, code: str) -> bool:
    return get_db().execute("SELECT 1 FROM favorites WHERE user_id = ? AND code = ?", (user_id, code)).fetchone() is not None


def toggle_favorite(user_id: int, code: str) -> bool:
    conn = get_db()
    if is_favorite(user_id, code):
        conn.execute("DELETE FROM favorites WHERE user_id = ? AND code = ?", (user_id, code))
        conn.commit()
        return False
    conn.execute("INSERT INTO favorites (user_id, code, created_at) VALUES (?, ?, ?)", (user_id, code, time.time()))
    conn.commit()
    return True


def get_user_favorites(user_id: int) -> list[str]:
    rows = get_db().execute("SELECT code FROM favorites WHERE user_id = ? ORDER BY created_at DESC", (user_id,)).fetchall()
    return [r[0] for r in rows]


def toggle_vote(user_id: int, code: str, vote: int) -> int:
    conn = get_db()
    row = conn.execute("SELECT vote FROM ratings WHERE user_id = ? AND code = ?", (user_id, code)).fetchone()
    if row and row[0] == vote:
        conn.execute("DELETE FROM ratings WHERE user_id = ? AND code = ?", (user_id, code))
        conn.commit()
        return 0
    conn.execute("INSERT OR REPLACE INTO ratings (user_id, code, vote) VALUES (?, ?, ?)", (user_id, code, vote))
    conn.commit()
    return vote


def get_rating_info(user_id: int, code: str) -> tuple[int, int, int]:
    conn = get_db()
    likes = conn.execute("SELECT COUNT(*) FROM ratings WHERE code = ? AND vote = 1", (code,)).fetchone()[0]
    dislikes = conn.execute("SELECT COUNT(*) FROM ratings WHERE code = ? AND vote = -1", (code,)).fetchone()[0]
    row = conn.execute("SELECT vote FROM ratings WHERE user_id = ? AND code = ?", (user_id, code)).fetchone()
    return likes, dislikes, (row[0] if row else 0)


def get_rating_counts(code: str) -> tuple[int, int]:
    conn = get_db()
    likes = conn.execute("SELECT COUNT(*) FROM ratings WHERE code = ? AND vote = 1", (code,)).fetchone()[0]
    dislikes = conn.execute("SELECT COUNT(*) FROM ratings WHERE code = ? AND vote = -1", (code,)).fetchone()[0]
    return likes, dislikes


def unlock_achievement(user_id: int, ach_id: str) -> bool:
    if ach_id not in ACHIEVEMENTS:
        return False
    conn = get_db()
    cur = conn.execute(
        "INSERT OR IGNORE INTO achievements (user_id, ach_id, unlocked_at) VALUES (?, ?, ?)",
        (user_id, ach_id, time.time()),
    )
    conn.commit()
    return cur.rowcount > 0


def get_user_achievements(user_id: int) -> list[str]:
    rows = get_db().execute("SELECT ach_id FROM achievements WHERE user_id = ? ORDER BY unlocked_at ASC", (user_id,)).fetchall()
    return [r[0] for r in rows if r[0] in ACHIEVEMENTS]


def check_view_achievements(user_id: int, code: str) -> list[str]:
    unlocked: list[str] = []
    if 0 <= datetime.now().hour < 5 and unlock_achievement(user_id, "night"):
        unlocked.append("night")

    conn = get_db()
    today_cnt = conn.execute("SELECT COUNT(*) FROM views WHERE user_id = ? AND viewed_at >= ?", (user_id, get_today_start_ts())).fetchone()[0]
    if today_cnt >= 5 and unlock_achievement(user_id, "marathon"):
        unlocked.append("marathon")

    if code in load_catalog():
        unique_cnt = conn.execute("SELECT COUNT(DISTINCT user_id) FROM views WHERE code = ?", (code,)).fetchone()[0]
        if 1 <= unique_cnt <= 10 and unlock_achievement(user_id, "pioneer"):
            unlocked.append("pioneer")
    return unlocked


def count_approved_reviews(code: str) -> int:
    return get_db().execute("SELECT COUNT(*) FROM reviews WHERE code = ? AND status = 'approved'", (code,)).fetchone()[0]


def normalize_search_title(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]+", " ", (text or "").lower(), flags=re.UNICODE)
    return re.sub(r"\s+", " ", cleaned).strip()


def parse_weekdays(raw_text: str) -> str | None:
    tokens = [t.strip().lower() for t in re.split(r"[,;\s]+", raw_text or "") if t.strip()]
    days: list[int] = []
    for tok in tokens:
        if tok in WEEKDAY_MAP:
            d = WEEKDAY_MAP[tok]
            if d not in days:
                days.append(d)
        else:
            return None
    if not days:
        return None
    days.sort()
    return ",".join(str(d) for d in days)


def format_weekdays(days_str: str | None) -> str:
    if not days_str:
        return ""
    labels = []
    for part in days_str.split(","):
        if part.isdigit():
            idx = int(part)
            if 0 <= idx < 7:
                labels.append(WEEKDAY_SHORT[idx])
    return ", ".join(labels)


def get_uploaded_progress(item: dict) -> tuple[dict[int, int], int, int]:
    season_counts: dict[int, int] = {}
    if is_episodic(item):
        for seasons in item.get("voices", {}).values():
            for sname, eplist in seasons.items():
                if str(sname).isdigit():
                    snum = int(sname)
                    season_counts[snum] = max(season_counts.get(snum, 0), len(eplist))
    if not season_counts:
        return {}, 0, 0
    max_s = max(season_counts.keys())
    return season_counts, max_s, season_counts[max_s]


def _row_to_tracker(row) -> dict:
    return {
        "code": row[0],
        "source": row[1],
        "ext_id": row[2],
        "ext_title": row[3],
        "ext_year": row[4],
        "schedule_days": row[5],
        "auto_note": row[6],
        "last_checked": float(row[7] or 0),
        "last_notified_season": int(row[8] or 0),
        "last_notified_ep": int(row[9] or 0),
        "last_notified_date": row[10],
        "snooze_until": float(row[11] or 0),
    }


def get_tracker(code: str) -> dict | None:
    row = get_db().execute(
        """
        SELECT code, source, ext_id, ext_title, ext_year, schedule_days, auto_note,
               last_checked, last_notified_season, last_notified_ep, last_notified_date, snooze_until
        FROM series_tracker WHERE code = ?
        """,
        (code.lower(),),
    ).fetchone()
    return _row_to_tracker(row) if row else None


def get_all_trackers() -> dict[str, dict]:
    rows = get_db().execute(
        """
        SELECT code, source, ext_id, ext_title, ext_year, schedule_days, auto_note,
               last_checked, last_notified_season, last_notified_ep, last_notified_date, snooze_until
        FROM series_tracker
        """
    ).fetchall()
    return {r[0]: _row_to_tracker(r) for r in rows}


def upsert_tracker(
    code: str,
    source: str,
    ext_id: str | None = None,
    ext_title: str | None = None,
    ext_year: str | None = None,
    schedule_days: str | None = None,
    auto_note: str | None = None,
    reset_notify: bool = True,
) -> None:
    code = code.lower()
    existing = get_tracker(code)
    if existing and not reset_notify:
        ns, ne = existing["last_notified_season"], existing["last_notified_ep"]
        nd, snz = existing["last_notified_date"], existing["snooze_until"]
        lc = existing["last_checked"]
    else:
        ns, ne, nd, snz, lc = 0, 0, None, 0.0, 0.0
    conn = get_db()
    conn.execute(
        """
        INSERT OR REPLACE INTO series_tracker (
            code, source, ext_id, ext_title, ext_year, schedule_days, auto_note,
            last_checked, last_notified_season, last_notified_ep, last_notified_date, snooze_until
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (code, source, ext_id, ext_title, ext_year, schedule_days, auto_note, lc, ns, ne, nd, snz),
    )
    conn.commit()


def update_tracker_check(code: str, note: str | None = None, clear_snooze: bool = False) -> None:
    conn = get_db()
    if clear_snooze:
        conn.execute(
            "UPDATE series_tracker SET last_checked = ?, auto_note = ?, snooze_until = 0 WHERE code = ?",
            (time.time(), note, code.lower()),
        )
    else:
        conn.execute(
            "UPDATE series_tracker SET last_checked = ?, auto_note = ? WHERE code = ?",
            (time.time(), note, code.lower()),
        )
    conn.commit()


def mark_tracker_notified(
    code: str, season: int, ep: int, date_str: str | None = None
) -> None:
    conn = get_db()
    conn.execute(
        """
        UPDATE series_tracker
        SET last_notified_season = ?, last_notified_ep = ?, last_notified_date = ?, snooze_until = 0, last_checked = ?
        WHERE code = ?
        """,
        (season, ep, date_str, time.time(), code.lower()),
    )
    conn.commit()


def snooze_tracker(code: str, hours: int = 24) -> None:
    conn = get_db()
    conn.execute(
        "UPDATE series_tracker SET snooze_until = ? WHERE code = ?",
        (time.time() + hours * 3600, code.lower()),
    )
    conn.commit()


def set_tracker_status(code: str, source: str, note: str | None = None) -> None:
    code = code.lower()
    existing = get_tracker(code)
    if existing:
        conn = get_db()
        conn.execute(
            "UPDATE series_tracker SET source = ?, auto_note = ?, snooze_until = 0 WHERE code = ?",
            (source, note, code),
        )
        conn.commit()
    else:
        upsert_tracker(code, source=source, auto_note=note)


def get_user_rank(total_views: int) -> tuple[str, str]:
    if total_views >= 50:
        return "👑 Легенда дивана", "Максимальное звание достигнуто!"
    if total_views >= 20:
        return "🧐 Кинокритик", f"До «👑 Легенда дивана»: ещё {50 - total_views} просм."
    if total_views >= 5:
        return "📺 Сериаломан", f"До «🧐 Кинокритик»: ещё {20 - total_views} просм."
    return "🍿 Зритель", f"До «📺 Сериаломан»: ещё {5 - total_views} просм."


def get_user_profile_stats(user_id: int) -> dict:
    rows = get_db().execute("SELECT code, COUNT(*) FROM views WHERE user_id = ? GROUP BY code", (user_id,)).fetchall()
    catalog = load_catalog()
    movies = series = shows = cartoons = other = 0
    for code, cnt in rows:
        item = catalog.get(code)
        if item:
            if item["type"] == "movie":
                movies += cnt
            elif item["type"] == "show":
                shows += cnt
            elif item["type"] == "cartoons":
                cartoons += cnt
            else:
                series += cnt
        elif code.startswith("m_"):
            movies += cnt
        elif code.startswith("ep_"):
            series += cnt
        else:
            other += cnt

    total = movies + series + shows + cartoons + other
    cat_counts = sorted(
        [("🎬 Фильмы", movies), ("📺 Сериалы", series), ("🧸 Мультфильмы", cartoons), ("🎭 Шоу", shows)],
        key=lambda x: x[1],
        reverse=True,
    )
    rank_name, rank_next = get_user_rank(total)
    return {
        "total": total,
        "movies": movies,
        "series": series,
        "shows": shows,
        "cartoons": cartoons,
        "fav_section": cat_counts[0][0] if cat_counts[0][1] > 0 else "Пока не определён",
        "rank_name": rank_name,
        "rank_next": rank_next,
        "fav_cnt": sum(1 for c in get_user_favorites(user_id) if c in catalog),
        "subs_cnt": sum(1 for c in get_user_subscribed_codes(user_id) if c in catalog),
        "achievements": get_user_achievements(user_id),
    }


def get_today_start_ts() -> float:
    return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def get_today_views_rows() -> list[tuple[int, str, str | None, str, int, float]]:
    rows = get_db().execute(
        """
        SELECT v.user_id, COALESCE(u.first_name, 'Зритель'), u.username, v.code, v.msg_id, v.viewed_at
        FROM views v LEFT JOIN users u ON u.user_id = v.user_id
        WHERE v.viewed_at >= ? ORDER BY v.viewed_at DESC
        """,
        (get_today_start_ts(),),
    ).fetchall()
    return [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]


def save_pending_start(user_id: int, arg: str) -> None:
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO pending_starts (user_id, arg) VALUES (?, ?)", (user_id, arg))
    conn.commit()


def pop_pending_start(user_id: int) -> str | None:
    conn = get_db()
    row = conn.execute("SELECT arg FROM pending_starts WHERE user_id = ?", (user_id,)).fetchone()
    if row:
        conn.execute("DELETE FROM pending_starts WHERE user_id = ?", (user_id,))
        conn.commit()
        return row[0]
    return None


def track_service_message(chat_id: int, message_id: int) -> None:
    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO service_messages (chat_id, message_id) VALUES (?, ?)", (chat_id, message_id))
    conn.commit()


def pop_service_messages(chat_id: int) -> list[int]:
    conn = get_db()
    rows = conn.execute("SELECT message_id FROM service_messages WHERE chat_id = ?", (chat_id,)).fetchall()
    if rows:
        conn.execute("DELETE FROM service_messages WHERE chat_id = ?", (chat_id,))
        conn.commit()
    return [r[0] for r in rows]


def schedule_video_delete(chat_id: int, message_id: int, delay: int) -> None:
    conn = get_db()
    conn.execute("INSERT INTO delete_queue (chat_id, message_id, delete_at) VALUES (?, ?, ?)", (chat_id, message_id, time.time() + delay))
    conn.commit()


# ===================== КАТАЛОГ (data/series.json) =====================

def is_single_video(item: dict | None) -> bool:
    if not item:
        return False
    t = item.get("type")
    if t == "movie":
        return True
    return t == "cartoons" and item.get("msg_id") is not None


def is_episodic(item: dict | None) -> bool:
    if not item:
        return False
    t = item.get("type")
    if t in ("series", "show"):
        return True
    if t == "cartoons":
        return item.get("msg_id") is None
    return False


def item_icon(item: dict) -> str:
    t = item.get("type")
    if t == "movie":
        return "🎬"
    if t == "show":
        return "🎭"
    if t == "cartoons":
        return "🧸"
    return "📺"


def ep_word(item: dict, form: str = "cap") -> str:
    is_show = item.get("type") == "show"
    mapping = {
        "cap": "Выпуск" if is_show else "Серия",
        "short": "вып." if is_show else "сер.",
        "gen_pl": "выпусков" if is_show else "серий",
        "next": "Следующий выпуск" if is_show else "Следующая серия",
        "prompt": "выпуск" if is_show else "серию",
    }
    return mapping.get(form, "Выпуск" if is_show else "Серия")


def extract_youtube_id(raw: str | None) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if YOUTUBE_ID_RE.match(s):
        return s
    patterns = (
        r"(?:youtube\.com|youtube-nocookie\.com)/(?:watch\?(?:[^#&]*&)?v=|embed/|shorts/|live/|v/)([A-Za-z0-9_-]{11})",
        r"youtu\.be/([A-Za-z0-9_-]{11})",
    )
    for pat in patterns:
        m = re.search(pat, s, flags=re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def normalize_trailer_url(raw: str | None) -> str | None:
    vid = extract_youtube_id(raw)
    if not vid:
        return None
    return f"https://www.youtube.com/watch?v={vid}"


def set_item_trailer(code: str, raw_url: str | None) -> tuple[bool, str | None, str | None]:
    code = code.lower()
    catalog_data = load_catalog()
    item = catalog_data.get(code)
    if not item:
        return False, None, None
    if raw_url is None or not str(raw_url).strip():
        item["trailer"] = None
        save_catalog(catalog_data)
        return True, None, None
    vid = extract_youtube_id(raw_url)
    if not vid:
        return False, None, None
    norm = f"https://www.youtube.com/watch?v={vid}"
    item["trailer"] = norm
    save_catalog(catalog_data)
    return True, norm, vid


def normalize_genres(raw: object) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[,;/|]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(x) for x in raw]
    else:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for part in parts:
        cleaned = re.sub(r"\s+", " ", part).strip()
        if not cleaned:
            continue
        cleaned = cleaned[:32]
        low = cleaned.lower()
        if low in seen:
            continue
        seen.add(low)
        result.append(cleaned)
        if len(result) >= 6:
            break
    return result


def normalize_rating(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    else:
        s = str(raw).strip().replace(",", ".")
        if not s:
            return None
        try:
            val = float(s)
        except ValueError:
            return None
    if val < 0.0 or val > 10.0:
        return None
    return round(val, 1)


def set_item_meta(
    code: str,
    genres: object = ...,
    rating: object = ...,
) -> tuple[bool, list[str], float | None]:
    code = code.lower()
    catalog_data = load_catalog()
    item = catalog_data.get(code)
    if not item:
        return False, [], None
    if genres is not ...:
        item["genres"] = normalize_genres(genres)
    if rating is not ...:
        item["rating"] = normalize_rating(rating)
    save_catalog(catalog_data)
    return True, item.get("genres") or [], item.get("rating")


def normalize_item(code: str, raw: object) -> dict | None:
    if isinstance(raw, list):
        ids = [int(x) for x in raw if isinstance(x, int) or (isinstance(x, str) and x.isdigit())]
        return {"type": "series", "title": code, "year": None, "voices": {DEFAULT_VOICE: {"1": ids}} if ids else {}, "poster": None, "trailer": None, "genres": [], "rating": None}

    if isinstance(raw, dict):
        item_type = str(raw.get("type", "series")).lower()
        if item_type not in ("movie", "series", "show", "cartoons"):
            item_type = "series"
        title = str(raw.get("title") or code)
        poster = raw.get("poster") or None
        trailer = normalize_trailer_url(raw.get("trailer"))
        genres = normalize_genres(raw.get("genres"))
        rating = normalize_rating(raw.get("rating"))
        try:
            year = int(raw["year"]) if raw.get("year") is not None else None
        except (TypeError, ValueError):
            year = None

        if item_type == "movie" or (item_type == "cartoons" and raw.get("msg_id") is not None and not raw.get("voices")):
            mid = raw.get("msg_id")
            if isinstance(mid, int) or (isinstance(mid, str) and mid.isdigit()):
                return {
                    "type": item_type,
                    "title": title,
                    "year": year,
                    "msg_id": int(mid),
                    "poster": poster,
                    "trailer": trailer,
                    "genres": genres,
                    "rating": rating,
                }
            return None

        voices: dict[str, dict[str, list[int]]] = {}
        if isinstance(raw.get("voices"), dict):
            for vname, seasons_raw in raw["voices"].items():
                if not isinstance(seasons_raw, dict):
                    continue
                seasons_clean = {}
                for snum, eplist in seasons_raw.items():
                    if isinstance(eplist, list):
                        clean_ids = [int(x) for x in eplist if isinstance(x, int) or (isinstance(x, str) and x.isdigit())]
                        if clean_ids:
                            seasons_clean[str(snum)] = clean_ids
                if seasons_clean:
                    voices[str(vname)] = seasons_clean
        return {
            "type": item_type,
            "title": title,
            "year": year,
            "voices": voices,
            "poster": poster,
            "trailer": trailer,
            "genres": genres,
            "rating": rating,
        }
    return None


def load_catalog() -> dict[str, dict]:
    if DB_PATH.exists():
        try:
            raw = json.loads(DB_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                normalized = {}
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
    tmp_path = DB_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(DB_PATH)


def sorted_season_keys(seasons: dict[str, list[int]]) -> list[str]:
    return sorted(seasons.keys(), key=lambda s: (int(s) if s.isdigit() else 999999, s))


def default_voice_for(item: dict | None) -> str:
    if not is_episodic(item):
        return DEFAULT_VOICE
    voices = list(item.get("voices", {}).keys())
    if not voices:
        return DEFAULT_VOICE
    return DEFAULT_VOICE if (len(voices) > 1 and DEFAULT_VOICE in voices) else voices[0]


def format_title(code: str, item: dict) -> str:
    title = item.get("title") or code
    return f"{title} ({item['year']})" if item.get("year") else title


def count_series_episodes(item: dict) -> int:
    return sum(len(eps) for seasons in item.get("voices", {}).values() for eps in seasons.values())


def find_next_episode(user_id: int, code: str, item: dict) -> tuple[int, int, int, str, int, int] | None:
    voices = list(item.get("voices", {}).keys())
    if not voices:
        return None
    last_mid = get_last_viewed_msg_id(user_id, code)
    if last_mid is not None:
        for vi, vname in enumerate(voices):
            seasons = sorted_season_keys(item["voices"][vname])
            for si, sname in enumerate(seasons):
                eps = item["voices"][vname][sname]
                if last_mid in eps:
                    ei = eps.index(last_mid)
                    if ei + 1 < len(eps):
                        return vi, si, ei + 1, sname, ei + 2, len(seasons)
                    if si + 1 < len(seasons):
                        return vi, si + 1, 0, seasons[si + 1], 1, len(seasons)
                    return None
    watched = get_watched_ids(user_id, code)
    seasons = sorted_season_keys(item["voices"][voices[0]])
    for si, sname in enumerate(seasons):
        for ei, mid in enumerate(item["voices"][voices[0]][sname]):
            if mid not in watched:
                return 0, si, ei, sname, ei + 1, len(seasons)
    return None


def search_catalog_items(query: str, limit: int = 10) -> list[tuple[str, dict]]:
    catalog_data = load_catalog()
    q_low = query.strip().lower()
    if not q_low:
        return list(reversed(list(catalog_data.items())))[:limit]
    matches = []
    for code, item in catalog_data.items():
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
    return [(c, item) for _, c, item in matches[:limit]]


def add_episodes_to_catalog(
    code: str, voice: str, season: str, new_ids: list[int],
    title: str | None = None, year: int | None = None, poster: str | None = None,
    item_type: str = "series", strict_type: bool = True,
) -> tuple[bool, int, int, str]:
    catalog = load_catalog()
    item = catalog.get(code)
    if item and is_single_video(item):
        return False, 0, 0, "Этот код уже занят полнометражным фильмом или мультфильмом."
    if item and strict_type and item["type"] != item_type:
        hints = {
            "show": "Этот код уже занят шоу. Используйте /addsh.",
            "cartoons": "Этот код уже занят мультсериалом. Используйте /addcs.",
            "series": "Этот код уже занят сериалом. Используйте /add.",
        }
        return False, 0, 0, hints.get(item["type"], "Этот код уже занят другим разделом.")

    if not item:
        item = {"type": item_type, "title": title or code, "year": year, "voices": {}, "poster": poster, "trailer": None, "genres": [], "rating": None}
    else:
        if title:
            item["title"] = title
        if year is not None:
            item["year"] = year
        if poster:
            item["poster"] = poster

    existing = item.setdefault("voices", {}).setdefault(voice, {}).setdefault(season, [])
    added = 0
    for mid in new_ids:
        if mid not in existing:
            existing.append(mid)
            added += 1
    catalog[code] = item
    save_catalog(catalog)
    return True, added, len(existing), voice


def delete_episode_from_catalog(
    code: str, voice: str, season: str, ep_num: int
) -> tuple[bool, int | None, str]:
    code = code.lower()
    catalog = load_catalog()
    item = catalog.get(code)
    if not is_episodic(item):
        return False, None, "Сериал или шоу не найдены."
    seasons = item.get("voices", {}).get(voice)
    if not seasons or season not in seasons:
        return False, None, f"Не найдены озвучка «{voice}» или сезон «{season}»."
    eps = seasons[season]
    if ep_num < 1 or ep_num > len(eps):
        return False, None, f"В сезоне {season} всего {len(eps)}. Укажите номер от 1 до {len(eps)}."
    removed_id = eps.pop(ep_num - 1)
    if not eps:
        del seasons[season]
    if not seasons:
        del item["voices"][voice]
    save_catalog(catalog)
    return True, removed_id, ""


def parse_episode_tokens(raw_text: str) -> list[int]:
    ids: list[int] = []
    for token in raw_text.replace("_", " ").replace(",", " ").split():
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
        return ("catalog_movie" if is_single_video(catalog[clean]) else "catalog_series"), [clean]
    for prefix in ("m_", "film_"):
        if clean.startswith(prefix):
            val = clean[len(prefix):]
            return ("movie", [int(val)]) if val.isdigit() else ("invalid", [])
    if clean.startswith("s_"):
        body = clean[2:]
        parts = [p for p in body.split("_") if p]
        if "-" not in body and len(parts) == 2 and all(p.isdigit() for p in parts):
            start, end = int(parts[0]), int(parts[1])
            return ("series", list(range(start, end + 1))) if (start <= end and end - start <= 200) else ("invalid", [])
        ids = parse_episode_tokens(body)
        return ("series", ids) if (ids and len(ids) <= 300) else ("invalid", [])
    return ("movie", [int(clean)]) if clean.isdigit() else ("invalid", [])


def build_main_menu_view(
    user_id: int,
    full_name: str | None = None,
    webapp_url: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    builder = InlineKeyboardBuilder()
    builder.row(make_app_button("🍿 Открыть приложение КИНОБАЗА", webapp_url))

    viewer_name = html.escape(full_name or get_user_name(user_id))
    text = (
        f"👋 <b>Привет, {viewer_name}! Добро пожаловать в КИНОБАЗА</b> 🍿\n\n"
        "Каталог фильмов, сериалов, мультфильмов и шоу с рейтингами, жанрами, трейлерами и подборками в одном приложении.\n\n"
        "Нажми кнопку ниже, чтобы открыть каталог и выбрать, что посмотреть 👇"
    )
    return text, builder.as_markup()


def build_voices_view(
    user_id: int, code: str, item: dict, webapp_url: str | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    short = ep_word(item, "short")
    builder = InlineKeyboardBuilder()
    for vi, vname in enumerate(item.get("voices", {}).keys()):
        ep_total = sum(len(eps) for eps in item["voices"][vname].values())
        builder.row(InlineKeyboardButton(text=f"🎙 {vname} ({ep_total} {short})", callback_data=f"v:{code}:{vi}"))
    builder.row(make_app_button("🍿 Вернуться в приложение", webapp_url))
    return f"{item_icon(item)} <b>{html.escape(format_title(code, item))}</b>\n\nВыберите озвучку:", builder.as_markup()


def build_seasons_view(
    user_id: int, code: str, item: dict, voice_idx: int, webapp_url: str | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    voices = list(item.get("voices", {}).keys())
    vname = voices[voice_idx]
    seasons = sorted_season_keys(item["voices"][vname])
    short = ep_word(item, "short")
    builder = InlineKeyboardBuilder()
    for si, sname in enumerate(seasons):
        builder.button(text=f"Сезон {sname} ({len(item['voices'][vname][sname])} {short})", callback_data=f"s:{code}:{voice_idx}:{si}:0")
    builder.adjust(2)
    if len(voices) > 1:
        builder.row(InlineKeyboardButton(text="⬅️ К озвучкам", callback_data=f"vv:{code}"))
    builder.row(make_app_button("🍿 Вернуться в приложение", webapp_url))
    voice_line = f"\n🎙 Озвучка: {html.escape(vname)}" if len(voices) > 1 else ""
    return f"{item_icon(item)} <b>{html.escape(format_title(code, item))}</b>{voice_line}\n\nВыберите сезон:", builder.as_markup()


def build_episodes_keyboard(
    user_id: int, code: str, item: dict, voice_idx: int, season_idx: int, page: int, webapp_url: str | None = None
) -> InlineKeyboardMarkup:
    voices = list(item.get("voices", {}).keys())
    vname = voices[voice_idx]
    seasons = sorted_season_keys(item["voices"][vname])
    eps = item["voices"][vname][seasons[season_idx]]
    watched = get_watched_ids(user_id, code)
    unit_cap = ep_word(item, "cap")

    total_pages = max(1, (len(eps) + EPISODES_PER_PAGE - 1) // EPISODES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * EPISODES_PER_PAGE
    chunk = eps[start : start + EPISODES_PER_PAGE]

    builder = InlineKeyboardBuilder()
    for offset, msg_id in enumerate(chunk):
        ep_idx = start + offset
        builder.button(text=f"{'✅ ' if msg_id in watched else ''}{unit_cap} {ep_idx + 1}", callback_data=f"e:{code}:{voice_idx}:{season_idx}:{ep_idx}")
    builder.adjust(3)

    if total_pages > 1:
        builder.row(
            InlineKeyboardButton(text="⬅️" if page > 0 else "·", callback_data=f"s:{code}:{voice_idx}:{season_idx}:{page - 1}" if page > 0 else "noop"),
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton(text="➡️" if page < total_pages - 1 else "·", callback_data=f"s:{code}:{voice_idx}:{season_idx}:{page + 1}" if page < total_pages - 1 else "noop"),
        )
    nav_btns: list[InlineKeyboardButton] = []
    if len(seasons) > 1:
        nav_btns.append(InlineKeyboardButton(text="⬅️ К сезонам", callback_data=f"vs:{code}:{voice_idx}"))
    if len(voices) > 1:
        nav_btns.append(InlineKeyboardButton(text="⬅️ К озвучкам", callback_data=f"vv:{code}"))
    if nav_btns:
        builder.row(*nav_btns)
    builder.row(make_app_button("🍿 Вернуться в приложение", webapp_url))
    return builder.as_markup()


def build_episodes_view(
    user_id: int, code: str, item: dict, voice_idx: int, season_idx: int, page: int, timer_text: str, webapp_url: str | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    voices = list(item.get("voices", {}).keys())
    vname = voices[voice_idx]
    seasons = sorted_season_keys(item["voices"][vname])
    info_lines = [f"{item_icon(item)} <b>{html.escape(format_title(code, item))}</b>"]
    if len(voices) > 1:
        info_lines.append(f"🎙 Озвучка: {html.escape(vname)}")
    if len(seasons) > 1:
        info_lines.append(f"📂 Сезон {html.escape(seasons[season_idx])}")
    info_lines.append(f"\nВыберите {ep_word(item, 'prompt')} (видео удалится через {timer_text}):")
    return "\n".join(info_lines), build_episodes_keyboard(user_id, code, item, voice_idx, season_idx, page, webapp_url=webapp_url)


def build_next_episode_markup(
    code: str, item: dict, voice_idx: int, season_idx: int, ep_idx: int, webapp_url: str | None = None
) -> InlineKeyboardMarkup:
    voices = list(item.get("voices", {}).keys())
    seasons = sorted_season_keys(item["voices"][voices[voice_idx]])
    eps = item["voices"][voices[voice_idx]][seasons[season_idx]]
    builder = InlineKeyboardBuilder()
    if ep_idx + 1 < len(eps):
        builder.row(InlineKeyboardButton(text=f"▶️ {ep_word(item, 'next')} ({ep_idx + 2})", callback_data=f"n:{code}:{voice_idx}:{season_idx}:{ep_idx + 1}"))
    elif season_idx + 1 < len(seasons):
        builder.row(InlineKeyboardButton(text=f"▶️ Сезон {seasons[season_idx + 1]} · {ep_word(item, 'cap')} 1", callback_data=f"n:{code}:{voice_idx}:{season_idx + 1}:0"))
    builder.row(make_app_button("🍿 Вернуться в приложение", webapp_url))
    return builder.as_markup()


def build_tracked_view(page: int = 0, has_tmdb: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    trackers = get_all_trackers()
    episodic = sorted(
        [(c, v) for c, v in catalog.items() if is_episodic(v)],
        key=lambda x: str(x[1].get("title") or x[0]).lower(),
    )

    builder = InlineKeyboardBuilder()
    src_note = "TMDB + TVMaze" if has_tmdb else "TVMaze (добавь TMDB_API_KEY для рус. базы)"
    header = f"📡 <b>Отслеживание новых серий</b>\n<i>Источники: {src_note}</i>\n"

    if not episodic:
        builder.row(InlineKeyboardButton(text="🔄 Проверить сейчас", callback_data="trk:check"))
        return f"{header}\nВ каталоге пока нет сериалов или шоу.", builder.as_markup()

    lines: list[str] = []
    for code, item in episodic:
        tr = trackers.get(code)
        _, max_s, max_ep = get_uploaded_progress(item)
        prog = f"S{max_s}E{max_ep}" if max_s else "пусто"
        title = html.escape(format_title(code, item))
        if not tr:
            status = "⚪ не проверен"
        elif tr["source"] == "tmdb":
            status = f"🟢 TMDB: {html.escape(tr['ext_title'] or tr['ext_id'] or '')}"
        elif tr["source"] == "tvmaze":
            status = f"🟢 TVMaze: {html.escape(tr['ext_title'] or tr['ext_id'] or '')}"
        elif tr["source"] == "schedule":
            status = f"📅 график: {format_weekdays(tr['schedule_days'])}"
        elif tr["source"] == "disabled":
            status = "🔕 отключено"
        else:
            status = "🟡 не найден онлайн"
        lines.append(f"{item_icon(item)} <b>{title}</b> [<code>{code}</code>] · в базе: {prog}\n    {status}")

    total_pages = max(1, (len(lines) + TRACKER_PER_PAGE - 1) // TRACKER_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    chunk = lines[page * TRACKER_PER_PAGE : (page + 1) * TRACKER_PER_PAGE]

    if total_pages > 1:
        builder.row(
            InlineKeyboardButton(text="⬅️" if page > 0 else "·", callback_data=f"trk:list:{page - 1}" if page > 0 else "noop"),
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton(text="➡️" if page < total_pages - 1 else "·", callback_data=f"trk:list:{page + 1}" if page < total_pages - 1 else "noop"),
        )
    builder.row(
        InlineKeyboardButton(text="🔄 Проверить новинки", callback_data="trk:check"),
        InlineKeyboardButton(text="🤖 Найти все в сети", callback_data="trk:auto"),
    )
    footer = (
        "\n\n<i>Команды:</i>\n"
        "• <code>/track код [название]</code> — найти и привязать вручную\n"
        "• <code>/track_day код пт</code> — напоминать по дням недели\n"
        "• <code>/untrack код</code> — отключить слежку"
    )
    return f"{header}\n" + "\n".join(chunk) + footer, builder.as_markup()


def build_admin_today_view(mode: str = "users", page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    rows = get_today_views_rows()
    catalog = load_catalog()
    today_str = datetime.now().strftime("%d.%m.%Y")
    unique_users = len({r[0] for r in rows})
    movies_v = series_v = shows_v = cartoons_v = 0
    for _, _, _, code, _, _ in rows:
        item = catalog.get(code)
        if item:
            if item["type"] == "movie":
                movies_v += 1
            elif item["type"] == "show":
                shows_v += 1
            elif item["type"] == "cartoons":
                cartoons_v += 1
            else:
                series_v += 1
        elif code.startswith("m_"):
            movies_v += 1
        else:
            series_v += 1

    header = (
        f"📊 <b>Просмотры за сегодня ({today_str})</b>\n"
        f"👥 Уникальных зрителей: <b>{unique_users}</b>\n"
        f"▶️ Всего просмотров: <b>{len(rows)}</b> (🎬 {movies_v} · 📺 {series_v} · 🧸 {cartoons_v} · 🎭 {shows_v})\n"
    )
    builder = InlineKeyboardBuilder()
    if not rows:
        builder.row(InlineKeyboardButton(text="🔄 Обновить", callback_data=f"adm:today:{mode}:0"))
        return f"{header}\nСегодня просмотров ещё не было.", builder.as_markup()

    entries: list[str] = []
    if mode == "users":
        grouped: dict[int, dict] = {}
        for uid, fname, uname, code, _, ts in rows:
            rec = grouped.setdefault(uid, {"fname": fname, "uname": uname, "last_ts": ts, "items": {}})
            rec["items"][code] = rec["items"].get(code, 0) + 1
        for uid, rec in grouped.items():
            uname_s = f" (@{html.escape(rec['uname'])})" if rec["uname"] else ""
            u_link = f"<a href=\"tg://user?id={uid}\">{html.escape(rec['fname'])}</a>{uname_s}"
            watched_parts = []
            for code, cnt in rec["items"].items():
                item = catalog.get(code)
                t_str = f"{item_icon(item)} {html.escape(format_title(code, item))}" if item else html.escape(code)
                watched_parts.append(f"{t_str} ×{cnt}" if cnt > 1 else t_str)
            entries.append(f"• {u_link} ({datetime.fromtimestamp(rec['last_ts']).strftime('%H:%M')}): {', '.join(watched_parts)}")
        sub_header = "\n👥 <b>Кто и что смотрел сегодня:</b>"
    else:
        for uid, fname, uname, code, _, ts in rows:
            uname_s = f" (@{html.escape(uname)})" if uname else ""
            u_link = f"<a href=\"tg://user?id={uid}\">{html.escape(fname)}</a>{uname_s}"
            item = catalog.get(code)
            t_str = f"{item_icon(item)} {html.escape(format_title(code, item))}" if item else html.escape(code)
            entries.append(f"• <code>{datetime.fromtimestamp(ts).strftime('%H:%M')}</code> {u_link} → {t_str}")
        sub_header = "\n🕒 <b>Лента просмотров за сегодня:</b>"

    total_pages = max(1, (len(entries) + ADMIN_TODAY_PER_PAGE - 1) // ADMIN_TODAY_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    chunk = entries[page * ADMIN_TODAY_PER_PAGE : (page + 1) * ADMIN_TODAY_PER_PAGE]

    if total_pages > 1:
        builder.row(
            InlineKeyboardButton(text="⬅️" if page > 0 else "·", callback_data=f"adm:today:{mode}:{page - 1}" if page > 0 else "noop"),
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton(text="➡️" if page < total_pages - 1 else "·", callback_data=f"adm:today:{mode}:{page + 1}" if page < total_pages - 1 else "noop"),
        )
    other_mode = "log" if mode == "users" else "users"
    builder.row(
        InlineKeyboardButton(text="🕒 Лента по времени" if mode == "users" else "👥 Группировать по зрителям", callback_data=f"adm:today:{other_mode}:0"),
        InlineKeyboardButton(text="🔄 Обновить", callback_data=f"adm:today:{mode}:{page}"),
    )
    return f"{header}{sub_header}\n" + "\n".join(chunk), builder.as_markup()
