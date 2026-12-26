import copy
import html
import json
import logging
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
    "patron": ("☕", "Меценат", "Поддержал развитие проекта донатом"),
}

db: sqlite3.Connection | None = None
CATALOG_CACHE: dict[str, dict] = {}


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


def get_popular_codes(limit: int = 10) -> list[tuple[str, int]]:
    rows = get_db().execute(
        "SELECT code, COUNT(*) AS cnt FROM views GROUP BY code ORDER BY cnt DESC LIMIT ?",
        (limit * 2,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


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
    for tbl in ("subscriptions", "favorites", "ratings", "reviews", "series_tracker"):
        conn.execute(f"DELETE FROM {tbl} WHERE code = ?", (code,))
    conn.commit()


# --- Избранное ---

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


# --- Оценки ---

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


def get_top_rated_codes(limit: int = 10) -> list[tuple[str, int, int]]:
    rows = get_db().execute(
        """
        SELECT code, SUM(CASE WHEN vote = 1 THEN 1 ELSE 0 END) AS likes, SUM(CASE WHEN vote = -1 THEN 1 ELSE 0 END) AS dislikes
        FROM ratings GROUP BY code HAVING likes > 0 ORDER BY (likes - dislikes) DESC, likes DESC LIMIT ?
        """,
        (limit * 2,),
    ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


# --- Ачивки ---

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


def format_user_badges(user_id: int) -> str:
    return "".join(ACHIEVEMENTS[a][0] for a in get_user_achievements(user_id))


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


# --- Мини-отзывы ---

def add_review(user_id: int, code: str, text: str) -> int:
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO reviews (user_id, code, text, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
        (user_id, code, text, time.time()),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_review_by_id(review_id: int) -> tuple[int, int, str, str, str] | None:
    row = get_db().execute("SELECT id, user_id, code, text, status FROM reviews WHERE id = ?", (review_id,)).fetchone()
    return (row[0], row[1], row[2], row[3], row[4]) if row else None


def set_review_status(review_id: int, status: str) -> None:
    conn = get_db()
    conn.execute("UPDATE reviews SET status = ? WHERE id = ?", (status, review_id))
    conn.commit()


def count_approved_reviews(code: str) -> int:
    return get_db().execute("SELECT COUNT(*) FROM reviews WHERE code = ? AND status = 'approved'", (code,)).fetchone()[0]


def get_approved_reviews(code: str) -> list[tuple[int, str, str, float]]:
    rows = get_db().execute(
        """
        SELECT r.user_id, COALESCE(u.first_name, 'Зритель'), r.text, r.created_at
        FROM reviews r LEFT JOIN users u ON u.user_id = r.user_id
        WHERE r.code = ? AND r.status = 'approved' ORDER BY r.created_at DESC
        """,
        (code,),
    ).fetchall()
    return [(r[0], r[1], r[2], r[3]) for r in rows]


# --- Киновечер на двоих ---

def create_match_session(creator_id: int) -> str:
    sid = secrets.token_hex(4)
    conn = get_db()
    conn.execute(
        "INSERT INTO match_sessions (session_id, creator_id, partner_id, status, created_at) VALUES (?, ?, NULL, 'waiting', ?)",
        (sid, creator_id, time.time()),
    )
    conn.commit()
    return sid


def get_match_session(session_id: str) -> dict | None:
    row = get_db().execute(
        "SELECT session_id, creator_id, partner_id, status FROM match_sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return {"session_id": row[0], "creator_id": row[1], "partner_id": row[2], "status": row[3]} if row else None


def join_match_session(session_id: str, user_id: int) -> tuple[str, dict | None]:
    sess = get_match_session(session_id)
    if not sess:
        return "not_found", None
    if sess["creator_id"] == user_id or sess["partner_id"] == user_id:
        return "already_in", sess
    if sess["partner_id"] is not None:
        return "full", sess
    conn = get_db()
    conn.execute("UPDATE match_sessions SET partner_id = ?, status = 'active' WHERE session_id = ?", (user_id, session_id))
    conn.commit()
    sess["partner_id"] = user_id
    sess["status"] = "active"
    return "joined", sess


def record_match_vote(session_id: str, user_id: int, code: str, vote: int) -> bool:
    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO match_votes (session_id, user_id, code, vote) VALUES (?, ?, ?, ?)",
        (session_id, user_id, code, vote),
    )
    conn.commit()
    if vote != 1:
        return False
    sess = get_match_session(session_id)
    if not sess or not sess["partner_id"]:
        return False
    other_id = sess["partner_id"] if user_id == sess["creator_id"] else sess["creator_id"]
    row = conn.execute(
        "SELECT 1 FROM match_votes WHERE session_id = ? AND user_id = ? AND code = ? AND vote = 1",
        (session_id, other_id, code),
    ).fetchone()
    return row is not None


def pick_next_match_code(session_id: str, user_id: int) -> str | None:
    catalog = load_catalog()
    if not catalog:
        return None
    conn = get_db()
    voted = {r[0] for r in conn.execute("SELECT code FROM match_votes WHERE session_id = ? AND user_id = ?", (session_id, user_id)).fetchall()}
    remaining = [c for c in catalog.keys() if c not in voted]
    if not remaining:
        return None
    sess = get_match_session(session_id)
    if sess and sess["partner_id"]:
        other_id = sess["partner_id"] if user_id == sess["creator_id"] else sess["creator_id"]
        partner_likes = [
            r[0] for r in conn.execute(
                "SELECT code FROM match_votes WHERE session_id = ? AND user_id = ? AND vote = 1",
                (session_id, other_id),
            ).fetchall() if r[0] in remaining
        ]
        if partner_likes and random.random() < 0.5:
            return random.choice(partner_likes)
    return random.choice(remaining)


# --- Трекинг выхода новых серий (для админа) ---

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
    """Возвращает: ({сезон: макс_загружено_серий}, макс_сезон, кол-во_в_макс_сезоне)."""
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


def delete_tracker(code: str) -> None:
    conn = get_db()
    conn.execute("DELETE FROM series_tracker WHERE code = ?", (code.lower(),))
    conn.commit()


# --- Профиль, звания и аналитика ---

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
    movies = series = shows = other = 0
    for code, cnt in rows:
        item = catalog.get(code)
        if item:
            if item["type"] == "movie":
                movies += cnt
            elif item["type"] == "show":
                shows += cnt
            else:
                series += cnt
        elif code.startswith("m_"):
            movies += cnt
        elif code.startswith("ep_"):
            series += cnt
        else:
            other += cnt

    total = movies + series + shows + other
    cat_counts = sorted([("🎬 Фильмы", movies), ("📺 Сериалы", series), ("🎭 Шоу", shows)], key=lambda x: x[1], reverse=True)
    rank_name, rank_next = get_user_rank(total)
    return {
        "total": total,
        "movies": movies,
        "series": series,
        "shows": shows,
        "fav_section": cat_counts[0][0] if cat_counts[0][1] > 0 else "Пока не определён",
        "rank_name": rank_name,
        "rank_next": rank_next,
        "fav_cnt": sum(1 for c in get_user_favorites(user_id) if c in catalog),
        "subs_cnt": sum(1 for c in get_user_subscribed_codes(user_id) if c in catalog),
        "achievements": get_user_achievements(user_id),
    }


def get_top_viewers(limit: int = 15) -> list[tuple[int, str, str | None, int]]:
    rows = get_db().execute(
        """
        SELECT v.user_id, COALESCE(u.first_name, 'Зритель'), u.username, COUNT(*) AS cnt
        FROM views v LEFT JOIN users u ON u.user_id = v.user_id
        GROUP BY v.user_id ORDER BY cnt DESC LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [(r[0], r[1], r[2], r[3]) for r in rows]


def get_user_leaderboard_position(user_id: int) -> tuple[int | None, int]:
    conn = get_db()
    my_cnt = conn.execute("SELECT COUNT(*) FROM views WHERE user_id = ?", (user_id,)).fetchone()[0]
    if my_cnt == 0:
        return None, 0
    higher = conn.execute(
        "SELECT COUNT(*) FROM (SELECT user_id, COUNT(*) AS cnt FROM views GROUP BY user_id HAVING cnt > ?)",
        (my_cnt,),
    ).fetchone()[0]
    return higher + 1, my_cnt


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

def is_episodic(item: dict | None) -> bool:
    return bool(item and item.get("type") in ("series", "show"))


def item_icon(item: dict) -> str:
    t = item.get("type")
    return "🎬" if t == "movie" else ("🎭" if t == "show" else "📺")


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


def normalize_item(code: str, raw: object) -> dict | None:
    if isinstance(raw, list):
        ids = [int(x) for x in raw if isinstance(x, int) or (isinstance(x, str) and x.isdigit())]
        return {"type": "series", "title": code, "year": None, "voices": {DEFAULT_VOICE: {"1": ids}} if ids else {}, "poster": None}

    if isinstance(raw, dict):
        item_type = str(raw.get("type", "series")).lower()
        if item_type not in ("movie", "series", "show"):
            item_type = "series"
        title = str(raw.get("title") or code)
        poster = raw.get("poster") or None
        try:
            year = int(raw["year"]) if raw.get("year") is not None else None
        except (TypeError, ValueError):
            year = None

        if item_type == "movie":
            mid = raw.get("msg_id")
            if isinstance(mid, int) or (isinstance(mid, str) and mid.isdigit()):
                return {"type": "movie", "title": title, "year": year, "msg_id": int(mid), "poster": poster}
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
        return {"type": item_type, "title": title, "year": year, "voices": voices, "poster": poster}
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
    if item and item["type"] == "movie":
        return False, 0, 0, "Этот код уже занят фильмом."
    if item and strict_type and item["type"] != item_type:
        return False, 0, 0, "Этот код уже занят шоу. Используйте /addsh." if item["type"] == "show" else "Этот код уже занят сериалом. Используйте /add."

    if not item:
        item = {"type": item_type, "title": title or code, "year": year, "voices": {}, "poster": poster}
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


# ===================== ПАРСЕРЫ =====================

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
        return ("catalog_movie" if catalog[clean]["type"] == "movie" else "catalog_series"), [clean]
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


# ===================== МЕНЮ И КЛАВИАТУРЫ =====================

def build_share_url(bot_username: str, code: str, title: str) -> str:
    return f"https://t.me/share/url?url={quote(f'https://t.me/{bot_username}?start={code}')}&text={quote(f'Смотрю «{title}» в KINOBAZA 🍿')}"


def build_profile_share_url(bot_username: str, user_id: int, rank_name: str) -> str:
    return f"https://t.me/share/url?url={quote(f'https://t.me/{bot_username}?start=prof_{user_id}')}&text={quote(f'Мой профиль в KINOBAZA: {rank_name} 🍿 Посмотри мои ачивки!')}"


def build_duo_share_url(bot_username: str, session_id: str) -> str:
    return f"https://t.me/share/url?url={quote(f'https://t.me/{bot_username}?start=duo_{session_id}')}&text={quote('Го выберем, что посмотреть сегодня в KINOBAZA! 🎬 Жми на ссылку:')}"


def build_main_menu_view(
    user_id: int,
    channel_url: str | None = None,
    full_name: str | None = None,
    webapp_url: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    series_cnt = sum(1 for v in catalog.values() if v["type"] == "series")
    movies_cnt = sum(1 for v in catalog.values() if v["type"] == "movie")
    shows_cnt = sum(1 for v in catalog.values() if v["type"] == "show")
    subs_cnt = sum(1 for c in get_user_subscribed_codes(user_id) if c in catalog)
    fav_cnt = sum(1 for c in get_user_favorites(user_id) if c in catalog)
    total_users, active_24h = get_users_stats()

    builder = InlineKeyboardBuilder()
    if webapp_url:
        builder.row(
            InlineKeyboardButton(
                text="🍿 Открыть приложение КИНОБАЗА",
                web_app=WebAppInfo(url=webapp_url),
            )
        )
    builder.row(InlineKeyboardButton(text="🔎 Поиск по названию", callback_data="m:search"))
    builder.row(
        InlineKeyboardButton(text=f"📺 Сериалы ({series_cnt})", callback_data="m:cat:series:0"),
        InlineKeyboardButton(text=f"🎬 Фильмы ({movies_cnt})", callback_data="m:cat:movie:0"),
    )
    builder.row(
        InlineKeyboardButton(text=f"🎭 Шоу ({shows_cnt})", callback_data="m:cat:show:0"),
        InlineKeyboardButton(text="🆕 Новинки", callback_data="m:cat:new:0"),
    )
    builder.row(
        InlineKeyboardButton(text="🔥 Популярное", callback_data="m:top"),
        InlineKeyboardButton(text="🏆 Выбор зрителей", callback_data="m:choice"),
    )
    builder.row(
        InlineKeyboardButton(text="▶️ Продолжить", callback_data="m:hist"),
        InlineKeyboardButton(text=f"❤️ Избранное ({fav_cnt})", callback_data="m:fav"),
    )
    builder.row(
        InlineKeyboardButton(text="👤 Мой профиль", callback_data="m:prof"),
        InlineKeyboardButton(text=f"🔔 Подписки ({subs_cnt})", callback_data="m:subs"),
    )
    builder.row(
        InlineKeyboardButton(text="🎬 Киновечер на двоих", callback_data="m:duo"),
        InlineKeyboardButton(text="🎲 Случайное", callback_data="m:rnd:"),
    )
    builder.row(
        InlineKeyboardButton(text="📩 Заказать", callback_data="m:req"),
        InlineKeyboardButton(text="☕ Поддержать", callback_data="m:donate"),
    )
    if channel_url:
        builder.row(InlineKeyboardButton(text="📢 Наш канал-витрина", url=channel_url))

    viewer_name = html.escape(full_name or get_user_name(user_id))
    text = (
        f"👋 <b>Привет, {viewer_name}! Добро пожаловать в KINOBAZA</b> 🍿\n\n"
        "Твой бесплатный кинотеатр прямо в Telegram — фильмы, сериалы и популярные шоу без лишней рекламы.\n\n"
        f"📂 В базе: <b>{series_cnt}</b> сериалов · <b>{movies_cnt}</b> фильмов · <b>{shows_cnt}</b> шоу\n"
        f"👥 Нас уже: <b>{total_users}</b> (активных за сутки: <b>{active_24h}</b>)\n\n"
        "Выбери раздел ниже или просто напиши название в этот чат 🔎"
    )
    return text, builder.as_markup()


def format_achievements_block(unlocked_ids: list[str], show_locked: bool = True) -> str:
    lines = [f"🏅 <b>Ачивки ({len(unlocked_ids)}/{len(ACHIEVEMENTS)}):</b>"]
    for aid, (emoji, title, desc) in ACHIEVEMENTS.items():
        if aid in unlocked_ids:
            lines.append(f"• {emoji} <b>{title}</b> — {desc}")
        elif show_locked:
            lines.append(f"• 🔒 <i>{title}</i> — {desc}")
    if len(lines) == 1:
        lines.append("<i>Пока нет открытых ачивок.</i>")
    return "\n".join(lines)


def build_profile_view(user_id: int, full_name: str, bot_username: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    st = get_user_profile_stats(user_id)
    pos, _ = get_user_leaderboard_position(user_id)
    pos_line = f"🏅 Место в рейтинге: <b>#{pos}</b>\n" if pos else ""

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🏅 Топ зрителей", callback_data="m:leaders"))
    if bot_username:
        builder.row(InlineKeyboardButton(text="📤 Поделиться профилем", url=build_profile_share_url(bot_username, user_id, st["rank_name"])))
    builder.row(
        InlineKeyboardButton(text=f"❤️ Избранное ({st['fav_cnt']})", callback_data="m:fav"),
        InlineKeyboardButton(text=f"🔔 Подписки ({st['subs_cnt']})", callback_data="m:subs"),
    )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))

    text = (
        f"👤 <b>Профиль киномана: {html.escape(full_name or 'Зритель')}</b>\n\n"
        f"🎖 Звание: <b>{st['rank_name']}</b>\n<i>{st['rank_next']}</i>\n\n"
        f"📊 <b>Статистика просмотров:</b>\n"
        f"• Всего просмотров: <b>{st['total']}</b>\n"
        f"• 🎬 Фильмы: <b>{st['movies']}</b> · 📺 Сериалы: <b>{st['series']}</b> · 🎭 Шоу: <b>{st['shows']}</b>\n"
        f"• Любимый раздел: <b>{st['fav_section']}</b>\n{pos_line}\n"
        f"{format_achievements_block(st['achievements'], show_locked=True)}"
    )
    return text, builder.as_markup()


def build_public_profile_view(target_user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    st = get_user_profile_stats(target_user_id)
    pos, _ = get_user_leaderboard_position(target_user_id)
    pos_line = f"🏅 Место в рейтинге: <b>#{pos}</b>\n" if pos else ""

    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="👤 Мой профиль", callback_data="m:prof"),
        InlineKeyboardButton(text="🏅 Топ зрителей", callback_data="m:leaders"),
    )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))

    text = (
        f"👤 <b>Профиль зрителя: {html.escape(get_user_name(target_user_id))}</b>\n\n"
        f"🎖 Звание: <b>{st['rank_name']}</b>\n"
        f"📊 Всего просмотров: <b>{st['total']}</b> (🎬 {st['movies']} · 📺 {st['series']} · 🎭 {st['shows']})\n"
        f"Любимый раздел: <b>{st['fav_section']}</b>\n{pos_line}\n"
        f"{format_achievements_block(st['achievements'], show_locked=False)}"
    )
    return text, builder.as_markup()


def build_top_viewers_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    leaders = get_top_viewers(15)
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="👤 Мой профиль", callback_data="m:prof"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    if not leaders:
        return "🏅 <b>Топ зрителей</b>\n\nСтатистика просмотров пока набирается.", builder.as_markup()

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = ["🏅 <b>Топ зрителей KINOBAZA</b>\n"]
    in_top = False
    for idx, (uid, fname, _, cnt) in enumerate(leaders, start=1):
        rank_name, _ = get_user_rank(cnt)
        badges = format_user_badges(uid)
        if uid == user_id:
            in_top = True
        lines.append(f"{medals.get(idx, f'{idx}.')} <b>{html.escape(fname)}</b> · {rank_name}{f' {badges}' if badges else ''} — <b>{cnt}</b>{' <b>← вы</b>' if uid == user_id else ''}")

    if not in_top:
        pos, my_cnt = get_user_leaderboard_position(user_id)
        if pos:
            my_rank, _ = get_user_rank(my_cnt)
            my_badges = format_user_badges(user_id)
            lines.append(f"\nВаше место: <b>#{pos}</b> ({my_rank}{f' {my_badges}' if my_badges else ''} — {my_cnt} просм.)")
    return "\n".join(lines), builder.as_markup()


def build_duo_intro_view() -> tuple[str, InlineKeyboardMarkup]:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="✨ Создать комнату", callback_data="duo:new"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    text = (
        "🎬 <b>Киновечер на двоих</b>\n\n"
        "Не можете решить, что посмотреть с другом или второй половинкой?\n"
        "1. Нажмите «✨ Создать комнату» и отправьте ссылку другу.\n"
        "2. Оба по очереди оценивайте фильмы, сериалы и шоу из базы (👍 / 👎).\n"
        "3. Как только оба лайкнете один и тот же тайтл — бот пришлёт <b>«🎉 Совпадение!»</b> и кнопку запуска!"
    )
    return text, builder.as_markup()


def build_duo_room_created_view(session_id: str, bot_username: str) -> tuple[str, InlineKeyboardMarkup]:
    deep_link = f"https://t.me/{bot_username}?start=duo_{session_id}"
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="📤 Отправить приглашение другу", url=build_duo_share_url(bot_username, session_id)))
    builder.row(InlineKeyboardButton(text="▶️ Начать выбирать", callback_data=f"duo:go:{session_id}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    text = (
        "🎬 <b>Комната «Киновечер на двоих» создана!</b>\n\n"
        f"Ссылка для друга:\n<code>{deep_link}</code>\n\n"
        "Отправьте ссылку кнопкой ниже — а сами уже можете начинать оценивать тайтлы!"
    )
    return text, builder.as_markup()


def build_duo_vote_view(session_id: str, user_id: int, bot_username: str) -> tuple[str, InlineKeyboardMarkup]:
    sess = get_match_session(session_id)
    if not sess:
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text="✨ Создать новую комнату", callback_data="duo:new"))
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "Комната не найдена.", builder.as_markup()

    code = pick_next_match_code(session_id, user_id)
    builder = InlineKeyboardBuilder()
    if not code:
        if not sess["partner_id"]:
            builder.row(InlineKeyboardButton(text="📤 Пригласить друга", url=build_duo_share_url(bot_username, session_id)))
        builder.row(InlineKeyboardButton(text="✨ Новая комната", callback_data="duo:new"))
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "🎬 <b>Киновечер на двоих</b>\n\nВы уже оценили все тайтлы в базе! Как только друг оценит те же варианты, бот сразу сообщит о совпадении.", builder.as_markup()

    item = load_catalog()[code]
    kind_map = {"movie": "Фильм", "show": "Шоу", "series": "Сериал"}
    extra_lines = [f"Категория: {kind_map.get(item['type'], 'Сериал')}"]
    if is_episodic(item):
        extra_lines.append(f"{'Выпусков' if item['type'] == 'show' else 'Серий'} в базе: {count_series_episodes(item)}")
    likes, dislikes = get_rating_counts(code)
    if likes or dislikes:
        extra_lines.append(f"Оценки зрителей: 👍 {likes} · 👎 {dislikes}")

    status_note = "🟢 Друг в комнате — выбираем!" if sess["partner_id"] else "⏳ Ждём друга по ссылке (можно уже выбирать)"
    builder.row(
        InlineKeyboardButton(text="👍 Хочу смотреть", callback_data=f"duo:v:{session_id}:{code}:1"),
        InlineKeyboardButton(text="👎 Пропустить", callback_data=f"duo:v:{session_id}:{code}:-1"),
    )
    if not sess["partner_id"]:
        builder.row(InlineKeyboardButton(text="📤 Пригласить друга", url=build_duo_share_url(bot_username, session_id)))
    builder.row(InlineKeyboardButton(text="🏠 Выйти в меню", callback_data="m:home"))

    text = f"🎬 <b>Киновечер на двоих</b>\n<i>{status_note}</i>\n\n{item_icon(item)} <b>{html.escape(format_title(code, item))}</b>\n" + "\n".join(extra_lines) + "\n\nБудем смотреть?"
    return text, builder.as_markup()


def build_reviews_view(code: str, item: dict, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    reviews = get_approved_reviews(code)
    title = html.escape(format_title(code, item))
    builder = InlineKeyboardBuilder()
    if not reviews:
        builder.row(InlineKeyboardButton(text="✍️ Написать первый отзыв", callback_data=f"rev:add:{code}"))
        builder.row(InlineKeyboardButton(text="⬅️ К карточке", callback_data=f"open:{code}"))
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return f"💬 <b>Отзывы: {item_icon(item)} {title}</b>\n\nОтзывов пока нет. Поделитесь впечатлениями без спойлеров — станьте первым!", builder.as_markup()

    total_pages = max(1, (len(reviews) + REVIEWS_PER_PAGE - 1) // REVIEWS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    chunk = reviews[page * REVIEWS_PER_PAGE : (page + 1) * REVIEWS_PER_PAGE]
    lines = [f"💬 <b>Отзывы: {item_icon(item)} {title}</b> (всего: {len(reviews)})\n"]
    for uid, fname, rtext, ts in chunk:
        badges = format_user_badges(uid)
        lines.append(f"👤 <b>{html.escape(fname)}</b>{f' {badges}' if badges else ''} <i>({datetime.fromtimestamp(ts).strftime('%d.%m.%Y')})</i>\n«{html.escape(rtext)}»\n")

    if total_pages > 1:
        builder.row(
            InlineKeyboardButton(text="⬅️" if page > 0 else "·", callback_data=f"rev:list:{code}:{page - 1}" if page > 0 else "noop"),
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton(text="➡️" if page < total_pages - 1 else "·", callback_data=f"rev:list:{code}:{page + 1}" if page < total_pages - 1 else "noop"),
        )
    builder.row(InlineKeyboardButton(text="✍️ Написать отзыв", callback_data=f"rev:add:{code}"))
    builder.row(
        InlineKeyboardButton(text="⬅️ К карточке", callback_data=f"open:{code}"),
        InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"),
    )
    return "\n".join(lines), builder.as_markup()


def build_review_prompt_view(code: str, item: dict) -> tuple[str, InlineKeyboardMarkup]:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data=f"rev:list:{code}:0"))
    text = (
        f"✍️ <b>Новый отзыв на {item_icon(item)} {html.escape(format_title(code, item))}</b>\n\n"
        "Напишите короткое мнение в следующем сообщении (от 5 до 200 символов, без спойлеров).\n\n"
        "<i>После быстрой проверки администратором отзыв появится в карточке.</i>"
    )
    return text, builder.as_markup()


def build_favorites_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    codes = [c for c in get_user_favorites(user_id) if c in catalog]
    builder = InlineKeyboardBuilder()
    if not codes:
        builder.row(InlineKeyboardButton(text="🆕 Открыть новинки", callback_data="m:cat:new:0"))
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "❤️ <b>Избранное («Посмотрю позже»)</b>\n\nСписок пока пуст. Нажмите «❤️ В избранное» в карточке любого фильма, сериала или шоу.", builder.as_markup()
    for code in codes[:15]:
        builder.row(InlineKeyboardButton(text=f"{item_icon(catalog[code])} {format_title(code, catalog[code])}", callback_data=f"open:{code}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    return f"❤️ <b>Избранное ({len(codes)})</b>\n\nВаши сохранённые фильмы, сериалы и шоу:", builder.as_markup()


def build_choice_view() -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    rated = [(c, l, d) for c, l, d in get_top_rated_codes(10) if c in catalog][:10]
    builder = InlineKeyboardBuilder()
    if not rated:
        builder.row(InlineKeyboardButton(text="🔥 Открыть популярное", callback_data="m:top"))
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "🏆 <b>Выбор зрителей</b>\n\nОценок пока нет. Ставьте 👍 или 👎 в карточках фильмов и сериалов!", builder.as_markup()
    for idx, (code, likes, dislikes) in enumerate(rated, start=1):
        dis_part = f" / 👎 {dislikes}" if dislikes else ""
        builder.row(InlineKeyboardButton(text=f"{idx}. {item_icon(catalog[code])} {format_title(code, catalog[code])} (👍 {likes}{dis_part})", callback_data=f"open:{code}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    return "🏆 <b>Выбор зрителей</b>\n\nЛучшее по оценкам пользователей бота:", builder.as_markup()


def build_donate_view(stars_amounts: list[int], donate_details: str = "") -> tuple[str, InlineKeyboardMarkup]:
    builder = InlineKeyboardBuilder()
    for amt in stars_amounts:
        builder.button(text=f"⭐ {amt} Stars", callback_data=f"don_star:{amt}")
    if stars_amounts:
        builder.adjust(2)
    if donate_details.strip():
        builder.row(InlineKeyboardButton(text="💸 Я перевёл по СБП", callback_data="don_sbp"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))

    lines = [
        "☕ <b>Добровольная поддержка проекта</b>\n",
        "Бот полностью бесплатный, но если он вам нравится — вы можете поддержать его развитие и оплату сервера любой комфортной суммой.\n",
        "<i>За любую поддержку вы получите особую ачивку «☕ Меценат» в профиль!</i>\n",
    ]
    if stars_amounts:
        lines.append("Выберите количество <b>Telegram Stars</b> кнопкой ниже:")
    if donate_details.strip():
        lines.append(
            f"\n💳 <b>Перевод по СБП:</b>\n<code>{html.escape(donate_details.strip())}</code>\n"
            "<i>(Нажмите на реквизиты, чтобы скопировать. После перевода нажмите «💸 Я перевёл по СБП»)</i>"
        )
    lines.append("\n<i>Спасибо каждому, кто помогает проекту расти! ❤️</i>")
    return "\n".join(lines), builder.as_markup()


def build_sbp_confirm_view() -> tuple[str, InlineKeyboardMarkup]:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="✅ Отправить уведомление админу", callback_data="don_sbp_send"))
    builder.row(InlineKeyboardButton(text="⬅️ Назад", callback_data="m:donate"))
    text = (
        "💸 <b>Подтверждение перевода по СБП</b>\n\n"
        "Напишите в следующем сообщении сумму или имя отправителя (например: <i>150 ₽, Алексей</i>), "
        "либо просто нажмите кнопку ниже, чтобы отправить уведомление без комментария."
    )
    return text, builder.as_markup()


def build_request_prompt_view() -> tuple[str, InlineKeyboardMarkup]:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="❌ Отмена / Главное меню", callback_data="m:home"))
    text = (
        "📩 <b>Стол заказов</b>\n\n"
        "Напишите в следующем сообщении название фильма, сериала или шоу, которое вы хотите увидеть в боте "
        "(можно указать год выхода и желаемую озвучку).\n\n"
        "<i>Заявка сразу улетит администратору. Как только добавим — бот пришлёт уведомление!</i>"
    )
    return text, builder.as_markup()


def build_search_help_view() -> tuple[str, InlineKeyboardMarkup]:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📺 Сериалы", callback_data="m:cat:series:0"),
        InlineKeyboardButton(text="🎬 Фильмы", callback_data="m:cat:movie:0"),
        InlineKeyboardButton(text="🎭 Шоу", callback_data="m:cat:show:0"),
    )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    text = (
        "🔎 <b>Поиск по базе</b>\n\n"
        "Просто отправьте в чат название (или часть названия) нужного фильма, сериала, шоу или год выхода.\n\n"
        "<i>Например: «Фоллаут», «Три острова» или «2026».</i>"
    )
    return text, builder.as_markup()


def build_catalog_page_view(kind: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    if kind == "series":
        items = sorted([(c, v) for c, v in catalog.items() if v["type"] == "series"], key=lambda x: str(x[1].get("title") or x[0]).lower())
        header, empty_msg = "📺 <b>Каталог сериалов</b>", "Сериалов в каталоге пока нет."
    elif kind == "movie":
        items = sorted([(c, v) for c, v in catalog.items() if v["type"] == "movie"], key=lambda x: str(x[1].get("title") or x[0]).lower())
        header, empty_msg = "🎬 <b>Каталог фильмов</b>", "Фильмов в каталоге пока нет."
    elif kind == "show":
        items = sorted([(c, v) for c, v in catalog.items() if v["type"] == "show"], key=lambda x: str(x[1].get("title") or x[0]).lower())
        header, empty_msg = "🎭 <b>Каталог шоу</b>", "Шоу в каталоге пока нет."
    else:
        items = list(reversed(list(catalog.items())))
        header, empty_msg = "🆕 <b>Новинки каталога</b>", "Каталог пока пуст."

    builder = InlineKeyboardBuilder()
    if not items:
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return f"{header}\n\n{empty_msg}", builder.as_markup()

    total_pages = max(1, (len(items) + CATALOG_PER_PAGE - 1) // CATALOG_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * CATALOG_PER_PAGE : (page + 1) * CATALOG_PER_PAGE]
    for code, item in chunk:
        extra = f" · {count_series_episodes(item)} {ep_word(item, 'short')}" if is_episodic(item) else ""
        builder.row(InlineKeyboardButton(text=f"{item_icon(item)} {format_title(code, item)}{extra}", callback_data=f"open:{code}"))

    if total_pages > 1:
        builder.row(
            InlineKeyboardButton(text="⬅️" if page > 0 else "·", callback_data=f"m:cat:{kind}:{page - 1}" if page > 0 else "noop"),
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"),
            InlineKeyboardButton(text="➡️" if page < total_pages - 1 else "·", callback_data=f"m:cat:{kind}:{page + 1}" if page < total_pages - 1 else "noop"),
        )
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    return f"{header} (всего: {len(items)})\n\nНажмите на нужный пункт:", builder.as_markup()


def build_popular_view() -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    popular = [(c, cnt) for c, cnt in get_popular_codes(10) if c in catalog][:10]
    builder = InlineKeyboardBuilder()
    if not popular:
        builder.row(InlineKeyboardButton(text="🆕 Открыть новинки", callback_data="m:cat:new:0"))
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "🔥 <b>Популярное</b>\n\nСтатистика просмотров пока набирается.", builder.as_markup()
    for idx, (code, cnt) in enumerate(popular, start=1):
        builder.row(InlineKeyboardButton(text=f"{idx}. {item_icon(catalog[code])} {format_title(code, catalog[code])} ({cnt})", callback_data=f"open:{code}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    return "🔥 <b>Популярное у зрителей</b>\n\nВыберите, что посмотреть:", builder.as_markup()


def build_history_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    codes = [c for c in get_user_history_codes(user_id, 10) if c in catalog][:8]
    builder = InlineKeyboardBuilder()
    if not codes:
        builder.row(
            InlineKeyboardButton(text="📺 Сериалы", callback_data="m:cat:series:0"),
            InlineKeyboardButton(text="🎬 Фильмы", callback_data="m:cat:movie:0"),
            InlineKeyboardButton(text="🎭 Шоу", callback_data="m:cat:show:0"),
        )
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "▶️ <b>Продолжить просмотр</b>\n\nВы ещё ничего не открывали из каталога.", builder.as_markup()

    for code in codes:
        item = catalog[code]
        title = item.get("title") or code
        if is_episodic(item):
            nxt = find_next_episode(user_id, code, item)
            if nxt is not None:
                vi, si, ei, sname, ep_num, total_s = nxt
                unit = ep_word(item, "cap")
                ep_label = f"С{sname} · {unit} {ep_num}" if total_s > 1 else f"{unit} {ep_num}"
                builder.row(InlineKeyboardButton(text=f"▶️ {title} · {ep_label}", callback_data=f"c:{code}:{vi}:{si}:{ei}"))
            else:
                builder.row(InlineKeyboardButton(text=f"✅ {format_title(code, item)} (открыть)", callback_data=f"open:{code}"))
        else:
            builder.row(InlineKeyboardButton(text=f"🎬 {format_title(code, item)}", callback_data=f"open:{code}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    return "▶️ <b>Продолжить просмотр</b>\n\nНажмите на сериал или шоу, чтобы <b>сразу запустить следующую серию/выпуск</b>:", builder.as_markup()


def build_my_subs_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    codes = [c for c in get_user_subscribed_codes(user_id) if c in catalog]
    builder = InlineKeyboardBuilder()
    if not codes:
        builder.row(
            InlineKeyboardButton(text="📺 Сериалы", callback_data="m:cat:series:0"),
            InlineKeyboardButton(text="🎭 Шоу", callback_data="m:cat:show:0"),
        )
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "🔔 <b>Мои подписки</b>\n\nВы пока не подписаны ни на один сериал или шоу.\nОткройте любой тайтл и нажмите «🔔 Уведомить о новых сериях/выпусках».", builder.as_markup()
    for code in codes[:15]:
        builder.row(InlineKeyboardButton(text=f"{item_icon(catalog[code])} {format_title(code, catalog[code])}", callback_data=f"open:{code}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    return f"🔔 <b>Мои подписки ({len(codes)})</b>\n\nПри выходе новых серий или выпусков бот сразу пришлёт вам уведомление:", builder.as_markup()


def build_random_view(exclude_code: str = "") -> tuple[str, InlineKeyboardMarkup]:
    catalog = load_catalog()
    codes = list(catalog.keys())
    builder = InlineKeyboardBuilder()
    if not codes:
        builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
        return "🎲 Каталог пока пуст.", builder.as_markup()

    code = random.choice([c for c in codes if c != exclude_code] or codes)
    item = catalog[code]
    kind_map = {"movie": "Фильм", "show": "Шоу", "series": "Сериал"}
    extra = f"\n{'Выпусков' if item['type'] == 'show' else 'Серий'} в базе: {count_series_episodes(item)}" if is_episodic(item) else ""
    likes, dislikes = get_rating_counts(code)
    if likes or dislikes:
        extra += f"\nОценки зрителей: 👍 {likes} · 👎 {dislikes}"

    builder.row(InlineKeyboardButton(text="▶️ Смотреть", callback_data=f"open:{code}"))
    if len(codes) > 1:
        builder.row(InlineKeyboardButton(text="🎲 Другой вариант", callback_data=f"m:rnd:{code}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))
    text = f"🎲 <b>Случайный выбор</b>\n\n{item_icon(item)} <b>{html.escape(format_title(code, item))}</b>\nКатегория: {kind_map.get(item['type'], 'Сериал')}{extra}"
    return text, builder.as_markup()


def sub_button_text(item: dict, sub_on: bool) -> str:
    if item.get("type") == "show":
        return "🔕 Отписаться от новых выпусков" if sub_on else "🔔 Уведомить о новых выпусках"
    return "🔕 Отписаться от новых серий" if sub_on else "🔔 Уведомить о новых сериях"


def add_item_action_buttons(
    builder: InlineKeyboardBuilder, user_id: int, code: str, item: dict,
    bot_username: str | None = None, include_sub: bool = True,
) -> None:
    likes, dislikes, my_vote = get_rating_info(user_id, code)
    rev_cnt = count_approved_reviews(code)
    builder.row(
        InlineKeyboardButton(text=f"👍 {likes}" + (" •" if my_vote == 1 else ""), callback_data=f"rate:{code}:1"),
        InlineKeyboardButton(text=f"👎 {dislikes}" + (" •" if my_vote == -1 else ""), callback_data=f"rate:{code}:-1"),
        InlineKeyboardButton(text=f"💬 Отзывы ({rev_cnt})", callback_data=f"rev:list:{code}:0"),
    )
    row_btns = [InlineKeyboardButton(text="💔 Из избранного" if is_favorite(user_id, code) else "❤️ В избранное", callback_data=f"fav:{code}")]
    if bot_username:
        row_btns.append(InlineKeyboardButton(text="📤 Поделиться", url=build_share_url(bot_username, code, format_title(code, item))))
    builder.row(*row_btns)
    if include_sub:
        builder.row(InlineKeyboardButton(text=sub_button_text(item, is_user_subscribed_series(user_id, code)), callback_data=f"sub:{code}"))
    builder.row(InlineKeyboardButton(text="🏠 Главное меню", callback_data="m:home"))


def build_movie_card_markup(user_id: int, code: str, item: dict, bot_username: str | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    add_item_action_buttons(builder, user_id, code, item, bot_username=bot_username, include_sub=False)
    return builder.as_markup()


def build_voices_view(user_id: int, code: str, item: dict, bot_username: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    short = ep_word(item, "short")
    builder = InlineKeyboardBuilder()
    for vi, vname in enumerate(item.get("voices", {}).keys()):
        ep_total = sum(len(eps) for eps in item["voices"][vname].values())
        builder.row(InlineKeyboardButton(text=f"🎙 {vname} ({ep_total} {short})", callback_data=f"v:{code}:{vi}"))
    add_item_action_buttons(builder, user_id, code, item, bot_username=bot_username, include_sub=True)
    return f"{item_icon(item)} <b>{html.escape(format_title(code, item))}</b>\n\nВыберите озвучку:", builder.as_markup()


def build_seasons_view(user_id: int, code: str, item: dict, voice_idx: int, bot_username: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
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
    add_item_action_buttons(builder, user_id, code, item, bot_username=bot_username, include_sub=True)
    voice_line = f"\n🎙 Озвучка: {html.escape(vname)}" if len(voices) > 1 else ""
    return f"{item_icon(item)} <b>{html.escape(format_title(code, item))}</b>{voice_line}\n\nВыберите сезон:", builder.as_markup()


def build_episodes_keyboard(
    user_id: int, code: str, item: dict, voice_idx: int, season_idx: int, page: int, bot_username: str | None = None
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
    add_item_action_buttons(builder, user_id, code, item, bot_username=bot_username, include_sub=True)
    return builder.as_markup()


def build_episodes_view(
    user_id: int, code: str, item: dict, voice_idx: int, season_idx: int, page: int, timer_text: str, bot_username: str | None = None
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
    return "\n".join(info_lines), build_episodes_keyboard(user_id, code, item, voice_idx, season_idx, page, bot_username=bot_username)


def build_next_episode_markup(
    code: str, item: dict, voice_idx: int, season_idx: int, ep_idx: int, include_open: bool = False
) -> InlineKeyboardMarkup | None:
    voices = list(item.get("voices", {}).keys())
    seasons = sorted_season_keys(item["voices"][voices[voice_idx]])
    eps = item["voices"][voices[voice_idx]][seasons[season_idx]]
    builder = InlineKeyboardBuilder()
    has_btn = False
    if ep_idx + 1 < len(eps):
        builder.row(InlineKeyboardButton(text=f"▶️ {ep_word(item, 'next')} ({ep_idx + 2})", callback_data=f"n:{code}:{voice_idx}:{season_idx}:{ep_idx + 1}"))
        has_btn = True
    elif season_idx + 1 < len(seasons):
        builder.row(InlineKeyboardButton(text=f"▶️ Сезон {seasons[season_idx + 1]} · {ep_word(item, 'cap')} 1", callback_data=f"n:{code}:{voice_idx}:{season_idx + 1}:0"))
        has_btn = True
    if include_open:
        builder.row(InlineKeyboardButton(text="📂 Открыть карточку", callback_data=f"open:{code}"))
        has_btn = True
    return builder.as_markup() if has_btn else None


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
    movies_v = series_v = shows_v = 0
    for _, _, _, code, _, _ in rows:
        item = catalog.get(code)
        if item:
            if item["type"] == "movie":
                movies_v += 1
            elif item["type"] == "show":
                shows_v += 1
            else:
                series_v += 1
        elif code.startswith("m_"):
            movies_v += 1
        else:
            series_v += 1

    header = (
        f"📊 <b>Просмотры за сегодня ({today_str})</b>\n"
        f"👥 Уникальных зрителей: <b>{unique_users}</b>\n"
        f"▶️ Всего просмотров: <b>{len(rows)}</b> (🎬 {movies_v} · 📺 {series_v} · 🎭 {shows_v})\n"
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