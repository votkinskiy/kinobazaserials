import asyncio
import hashlib
import hmac
import html
import io
import json
import logging
import os
import random
import secrets
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import LabeledPrice
from aiohttp import web

import catalog as cat

WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
POSTER_CACHE: OrderedDict[str, bytes] = OrderedDict()
POSTER_CACHE_MAX = 150

ADMIN_IDS = {977311156}
DONATE_STARS_AMOUNTS = [25, 50, 100, 250]
VIP_PRICE_STARS = int(os.getenv("VIP_PRICE_STARS", "100"))
VIP_DAYS = int(os.getenv("VIP_DAYS", "30"))
SBP_DETAILS = os.getenv("SBP_DETAILS", "").strip()
REQUEST_COOLDOWN: dict[int, float] = {}
INIT_DATA_MAX_AGE = int(os.getenv("INIT_DATA_MAX_AGE", "86400"))
POSTER_TOKEN_TTL = int(os.getenv("POSTER_TOKEN_TTL", "21600"))


def verify_init_data(
    init_data: str, bot_token: str, max_age_seconds: int = INIT_DATA_MAX_AGE
) -> dict | None:
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    except ValueError:
        return None
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None
    if max_age_seconds > 0:
        auth_raw = pairs.get("auth_date")
        if not auth_raw or not auth_raw.isdigit():
            return None
        auth_ts = int(auth_raw)
        now = time.time()
        if now - auth_ts > max_age_seconds or auth_ts - now > 300:
            return None
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc_hash, received_hash):
        return None
    user_raw = pairs.get("user")
    if not user_raw:
        return None
    try:
        return json.loads(user_raw)
    except json.JSONDecodeError:
        return None


def make_poster_token(user_id: int, bot_token: str) -> str:
    exp = int(time.time()) + max(300, POSTER_TOKEN_TTL)
    msg = f"{user_id}:{exp}".encode()
    key = hmac.new(b"PosterAccess", bot_token.encode(), hashlib.sha256).digest()
    sig = hmac.new(key, msg, hashlib.sha256).hexdigest()[:24]
    return f"{user_id}:{exp}:{sig}"


def verify_poster_token(token: str, bot_token: str) -> int | None:
    if not token or not bot_token:
        return None
    parts = token.strip().split(":")
    if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    uid, exp, sig = int(parts[0]), int(parts[1]), parts[2]
    if exp < int(time.time()):
        return None
    msg = f"{uid}:{exp}".encode()
    key = hmac.new(b"PosterAccess", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(key, msg, hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(expected, sig):
        return None
    return uid


@web.middleware
async def noindex_middleware(request: web.Request, handler):
    resp = await handler(request)
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return resp


async def handle_robots(request: web.Request) -> web.Response:
    return web.Response(text="User-agent: *\nDisallow: /\n", content_type="text/plain")


def _get_user_from_request(request: web.Request) -> dict | None:
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    user = verify_init_data(init_data, request.app["bot_token"])
    if user:
        cat.touch_user_from_dict(user)
    return user


async def handle_index(request: web.Request) -> web.StreamResponse:
    index_file = WEBAPP_DIR / "index.html"
    if not index_file.exists():
        return web.Response(text="webapp/index.html не найден", status=404)
    return web.FileResponse(index_file)


async def handle_bootstrap(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    user_id = int(tg_user["id"])
    sub_checker = request.app.get("sub_checker")
    can_watch = bool(await sub_checker(user_id, False)) if sub_checker else True
    ch_getter = request.app.get("channel_info_getter")
    channel_url = (ch_getter() if ch_getter else None) or ""
    poster_token = make_poster_token(user_id, request.app["bot_token"])

    catalog_data = cat.load_catalog()
    favs = set(cat.get_user_favorites(user_id)) if user_id else set()
    subs = set(cat.get_user_subscribed_codes(user_id)) if user_id else set()

    conn = cat.get_db()
    view_counts = dict(conn.execute("SELECT code, COUNT(*) FROM views GROUP BY code").fetchall())

    items = []
    for code, item in reversed(list(catalog_data.items())):
        if user_id:
            likes, dislikes, my_vote = cat.get_rating_info(user_id, code)
        else:
            likes, dislikes = cat.get_rating_counts(code)
            my_vote = 0
        items.append(
            {
                "code": code,
                "type": item["type"],
                "title": item.get("title") or code,
                "year": item.get("year"),
                "has_poster": bool(item.get("poster")),
                "trailer_id": cat.extract_youtube_id(item.get("trailer")),
                "trailer_url": item.get("trailer"),
                "genres": item.get("genres") or [],
                "rating": item.get("rating"),
                "is_episodic": cat.is_episodic(item),
                "episodes": cat.count_series_episodes(item) if cat.is_episodic(item) else 0,
                "likes": likes,
                "dislikes": dislikes,
                "my_vote": my_vote,
                "is_fav": code in favs,
                "is_sub": code in subs,
                "views": int(view_counts.get(code, 0)),
            }
        )

    continue_list = []
    profile = None
    if user_id:
        for code in cat.get_user_history_codes(user_id, limit=6):
            item = catalog_data.get(code)
            if not item:
                continue
            subtitle = "Мультфильм" if item["type"] == "cartoons" else "Фильм"
            if cat.is_episodic(item):
                nxt = cat.find_next_episode(user_id, code, item)
                if nxt:
                    _, _, _, sname, ep_num, total_s = nxt
                    unit = cat.ep_word(item, "cap")
                    subtitle = f"Сезон {sname}, {unit} {ep_num}" if total_s > 1 else f"{unit} {ep_num}"
                else:
                    subtitle = "Просмотрено"
            continue_list.append(
                {
                    "code": code,
                    "title": item.get("title") or code,
                    "subtitle": subtitle,
                    "has_poster": bool(item.get("poster")),
                    "type": item["type"],
                }
            )

        st = cat.get_user_profile_stats(user_id)
        unlocked = set(st["achievements"])
        vip_ts = cat.get_vip_until(user_id)
        profile = {
            "id": user_id,
            "name": tg_user.get("first_name") or cat.get_user_name(user_id),
            "is_vip": bool(vip_ts),
            "vip_until": datetime.fromtimestamp(vip_ts).strftime("%d.%m.%Y") if vip_ts else None,
            "rank_name": st["rank_name"],
            "rank_next": st["rank_next"],
            "total": st["total"],
            "movies": st["movies"],
            "series": st["series"],
            "shows": st["shows"],
            "cartoons": st["cartoons"],
            "achievements": [
                {
                    "id": aid,
                    "emoji": emoji,
                    "title": title,
                    "desc": desc,
                    "unlocked": aid in unlocked,
                }
                for aid, (emoji, title, desc) in cat.ACHIEVEMENTS.items()
            ],
        }

    return web.json_response(
        {
            "bot_username": request.app["bot_username"],
            "is_admin": bool(user_id and user_id in ADMIN_IDS),
            "can_watch": can_watch,
            "channel_url": channel_url,
            "poster_token": poster_token,
            "profile": profile,
            "continue": continue_list,
            "items": items,
            "stars_amounts": DONATE_STARS_AMOUNTS,
            "vip_price_stars": VIP_PRICE_STARS,
            "vip_days": VIP_DAYS,
            "sbp_details": SBP_DETAILS,
        }
    )


async def handle_watch(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    uid = int(tg_user["id"])
    sub_checker = request.app.get("sub_checker")
    if sub_checker and not await sub_checker(uid, False):
        return web.json_response({"error": "sub_required"}, status=403)
    body = await request.json()
    code = str(body.get("code") or "").lower()
    if code not in cat.load_catalog():
        return web.json_response({"error": "not_found"}, status=404)

    watch_handler = request.app.get("watch_handler")
    if not watch_handler:
        return web.json_response({"error": "not_configured"}, status=500)

    try:
        await watch_handler(int(tg_user["id"]), code)
        return web.json_response({"ok": True})
    except TelegramForbiddenError:
        return web.json_response({"error": "need_write_access"}, status=403)
    except Exception as exc:
        logging.error("Ошибка отправки %s пользователю %s: %s", code, tg_user["id"], exc)
        return web.json_response({"error": "send_failed"}, status=500)


async def handle_poster(request: web.Request) -> web.Response:
    bot_token = request.app["bot_token"]
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    token_q = request.query.get("t", "")
    authed = bool(verify_init_data(init_data, bot_token)) or (verify_poster_token(token_q, bot_token) is not None)
    if not authed:
        return web.Response(status=403)
    code = request.match_info["code"].lower()
    item = cat.load_catalog().get(code)
    file_id = item.get("poster") if item else None
    if not file_id:
        return web.Response(status=404)

    cached = POSTER_CACHE.get(file_id)
    if cached is not None:
        POSTER_CACHE.move_to_end(file_id)
        return web.Response(
            body=cached,
            content_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    bot: Bot = request.app["bot"]
    try:
        tg_file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buf)
        raw = buf.getvalue()
        POSTER_CACHE[file_id] = raw
        if len(POSTER_CACHE) > POSTER_CACHE_MAX:
            POSTER_CACHE.popitem(last=False)
        return web.Response(
            body=raw,
            content_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    except Exception as exc:
        logging.warning("Не удалось загрузить постер %s: %s", code, exc)
        return web.Response(status=404)


async def handle_toggle_fav(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await request.json()
    code = str(body.get("code") or "").lower()
    if code not in cat.load_catalog():
        return web.json_response({"error": "not_found"}, status=404)
    is_fav = cat.toggle_favorite(int(tg_user["id"]), code)
    return web.json_response({"is_fav": is_fav})


async def handle_toggle_sub(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await request.json()
    code = str(body.get("code") or "").lower()
    if code not in cat.load_catalog():
        return web.json_response({"error": "not_found"}, status=404)
    is_sub = cat.toggle_series_subscription(int(tg_user["id"]), code)
    return web.json_response({"is_sub": is_sub})


async def handle_rate(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await request.json()
    code = str(body.get("code") or "").lower()
    vote = int(body.get("vote") or 0)
    if vote not in (1, -1) or code not in cat.load_catalog():
        return web.json_response({"error": "bad_request"}, status=400)
    uid = int(tg_user["id"])
    cat.toggle_vote(uid, code, vote)
    likes, dislikes, my_vote = cat.get_rating_info(uid, code)
    return web.json_response({"likes": likes, "dislikes": dislikes, "my_vote": my_vote})


async def handle_request_order(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    uid = int(tg_user["id"])
    now = time.monotonic()
    if now - REQUEST_COOLDOWN.get(uid, 0.0) < 60:
        return web.json_response({"error": "cooldown"}, status=429)

    body = await request.json()
    text = str(body.get("text") or "").strip()[:500]
    if len(text) < 2:
        return web.json_response({"error": "too_short"}, status=400)

    REQUEST_COOLDOWN[uid] = now
    bot: Bot = request.app["bot"]
    fname = html.escape(tg_user.get("first_name") or "Зритель")
    uname = f" (@{html.escape(tg_user['username'])})" if tg_user.get("username") else ""
    vip_tag = " 👑 VIP" if cat.is_vip(uid) else ""
    admin_msg = (
        f"📩 <b>Новая заявка из приложения</b>{vip_tag}\n\n"
        f"👤 От: <a href=\"tg://user?id={uid}\">{fname}</a>{uname} [<code>{uid}</code>]\n"
        f"🎬 Запрос: <b>{html.escape(text)}</b>"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(chat_id=aid, text=admin_msg, parse_mode="HTML")
        except Exception as exc:
            logging.warning("Не удалось отправить заявку админу %s: %s", aid, exc)
    return web.json_response({"ok": True})


async def handle_donate_star(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await request.json()
    amount = int(body.get("amount") or 0)
    if amount <= 0 or amount > 10000:
        return web.json_response({"error": "bad_amount"}, status=400)

    bot: Bot = request.app["bot"]
    uid = int(tg_user["id"])
    try:
        link = await bot.create_invoice_link(
            title="Поддержка КИНОБАЗА ☕",
            description="Добровольная поддержка на хостинг и развитие проекта",
            payload=f"donate:{uid}:{amount}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Поддержка", amount=amount)],
        )
        return web.json_response({"url": link})
    except Exception as exc:
        logging.error("Ошибка создания ссылки Stars: %s", exc)
        return web.json_response({"error": "invoice_failed"}, status=500)


async def handle_vip_buy(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)

    bot: Bot = request.app["bot"]
    uid = int(tg_user["id"])
    try:
        link = await bot.create_invoice_link(
            title=f"👑 VIP-доступ на {VIP_DAYS} дней",
            description="Скачивание и пересылка любых фильмов и серий без ограничений + значок VIP",
            payload=f"vip:{uid}:{VIP_DAYS}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"VIP ({VIP_DAYS} дн.)", amount=VIP_PRICE_STARS)],
        )
        return web.json_response({"url": link})
    except Exception as exc:
        logging.error("Ошибка создания счёта VIP Stars: %s", exc)
        return web.json_response({"error": "invoice_failed"}, status=500)


def _duo_pick_next(sid: str, uid: int) -> str | None:
    catalog_data = cat.load_catalog()
    if not catalog_data:
        return None
    conn = cat.get_db()
    voted = {
        r[0]
        for r in conn.execute(
            "SELECT code FROM match_votes WHERE session_id = ? AND user_id = ?", (sid, uid)
        ).fetchall()
    }
    remaining = [c for c in catalog_data.keys() if c not in voted]
    if not remaining:
        return None
    row = conn.execute(
        "SELECT creator_id, partner_id FROM match_sessions WHERE session_id = ?", (sid,)
    ).fetchone()
    if row and row[1]:
        other_id = row[1] if uid == row[0] else row[0]
        partner_likes = [
            r[0]
            for r in conn.execute(
                "SELECT code FROM match_votes WHERE session_id = ? AND user_id = ? AND vote = 1",
                (sid, other_id),
            ).fetchall()
            if r[0] in remaining
        ]
        if partner_likes and random.random() < 0.5:
            return random.choice(partner_likes)
    return random.choice(remaining)


async def handle_duo_create(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    uid = int(tg_user["id"])
    sid = secrets.token_hex(4)
    conn = cat.get_db()
    conn.execute(
        "INSERT INTO match_sessions (session_id, creator_id, partner_id, status, created_at) VALUES (?, ?, NULL, 'waiting', ?)",
        (sid, uid, time.time()),
    )
    conn.commit()
    bot_username = request.app["bot_username"]
    share_url = f"https://t.me/share/url?url={quote(f'https://t.me/{bot_username}?startapp=duo_{sid}')}&text={quote('Го выберем, что посмотреть сегодня в КИНОБАЗА! 🎬')}"
    return web.json_response({"session_id": sid, "share_url": share_url, "next_code": _duo_pick_next(sid, uid)})


async def handle_duo_join(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    uid = int(tg_user["id"])
    body = await request.json()
    sid = str(body.get("session_id") or "").strip().lower()
    conn = cat.get_db()
    row = conn.execute(
        "SELECT creator_id, partner_id FROM match_sessions WHERE session_id = ?", (sid,)
    ).fetchone()
    if not row:
        return web.json_response({"error": "not_found"}, status=404)
    creator_id, partner_id = row
    if partner_id is None and creator_id != uid:
        conn.execute(
            "UPDATE match_sessions SET partner_id = ?, status = 'active' WHERE session_id = ?",
            (uid, sid),
        )
        conn.commit()
        partner_id = uid
    elif uid not in (creator_id, partner_id):
        return web.json_response({"error": "full"}, status=409)

    bot_username = request.app["bot_username"]
    share_url = f"https://t.me/share/url?url={quote(f'https://t.me/{bot_username}?startapp=duo_{sid}')}&text={quote('Го выберем, что посмотреть сегодня в КИНОБАЗА! 🎬')}"
    return web.json_response(
        {
            "session_id": sid,
            "has_partner": bool(partner_id),
            "share_url": share_url,
            "next_code": _duo_pick_next(sid, uid),
        }
    )


async def handle_duo_vote(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    uid = int(tg_user["id"])
    body = await request.json()
    sid = str(body.get("session_id") or "").strip().lower()
    code = str(body.get("code") or "").strip().lower()
    vote = int(body.get("vote") or 0)
    if vote not in (1, -1) or code not in cat.load_catalog():
        return web.json_response({"error": "bad_request"}, status=400)

    conn = cat.get_db()
    conn.execute(
        "INSERT OR REPLACE INTO match_votes (session_id, user_id, code, vote) VALUES (?, ?, ?, ?)",
        (sid, uid, code, vote),
    )
    conn.commit()

    matched = False
    if vote == 1:
        row = conn.execute(
            "SELECT creator_id, partner_id FROM match_sessions WHERE session_id = ?", (sid,)
        ).fetchone()
        if row and row[1]:
            other_id = row[1] if uid == row[0] else row[0]
            hit = conn.execute(
                "SELECT 1 FROM match_votes WHERE session_id = ? AND user_id = ? AND code = ? AND vote = 1",
                (sid, other_id, code),
            ).fetchone()
            if hit:
                matched = True
                item = cat.load_catalog().get(code)
                if item:
                    bot: Bot = request.app["bot"]
                    try:
                        await bot.send_message(
                            chat_id=other_id,
                            text=(
                                f"🎉 <b>Совпадение в «Киновечере на двоих»!</b>\n\n"
                                f"Вы оба выбрали: {cat.item_icon(item)} <b>{html.escape(cat.format_title(code, item))}</b> 🍿"
                            ),
                            reply_markup=cat.build_return_app_markup("🍿 Открыть приложение"),
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass

    return web.json_response(
        {
            "matched": matched,
            "matched_code": code if matched else None,
            "next_code": None if matched else _duo_pick_next(sid, uid),
        }
    )


async def handle_admin_trailer(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    if int(tg_user["id"]) not in ADMIN_IDS:
        return web.json_response({"error": "forbidden"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad_request"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "bad_request"}, status=400)
    code = str(body.get("code") or "").strip().lower()
    raw_url = str(body.get("url") or "").strip()
    if not code or code not in cat.load_catalog():
        return web.json_response({"error": "not_found"}, status=404)
    if raw_url and not cat.extract_youtube_id(raw_url):
        return web.json_response({"error": "invalid_youtube_url"}, status=400)
    ok, norm_url, yt_id = cat.set_item_trailer(code, raw_url or None)
    if not ok:
        return web.json_response({"error": "save_failed"}, status=400)
    return web.json_response({"ok": True, "trailer_id": yt_id, "trailer_url": norm_url})


async def handle_admin_meta(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    if int(tg_user["id"]) not in ADMIN_IDS:
        return web.json_response({"error": "forbidden"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad_request"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "bad_request"}, status=400)

    code = str(body.get("code") or "").strip().lower()
    if not code or code not in cat.load_catalog():
        return web.json_response({"error": "not_found"}, status=404)

    genres_arg = body["genres"] if "genres" in body else ...
    rating_arg = ...
    if "rating" in body:
        raw_r = body["rating"]
        if raw_r is None or (isinstance(raw_r, str) and not raw_r.strip()):
            rating_arg = None
        else:
            parsed_r = cat.normalize_rating(raw_r)
            if parsed_r is None:
                return web.json_response({"error": "invalid_rating"}, status=400)
            rating_arg = parsed_r

    ok, genres_clean, rating_clean = cat.set_item_meta(code, genres=genres_arg, rating=rating_arg)
    if not ok:
        return web.json_response({"error": "save_failed"}, status=400)
    return web.json_response({"ok": True, "genres": genres_clean, "rating": rating_clean})


def _serialize_admin_episodes(code: str, item: dict) -> dict:
    voices_out: dict[str, dict[str, list[int]]] = {}
    for vname, seasons in item.get("voices", {}).items():
        voices_out[vname] = {
            sname: list(seasons[sname])
            for sname in cat.sorted_season_keys(seasons)
        }
    return {
        "ok": True,
        "code": code,
        "type": item["type"],
        "default_voice": cat.default_voice_for(item),
        "voices": voices_out,
        "total_episodes": cat.count_series_episodes(item),
        "subscribers_count": len(cat.get_series_subscribers(code)),
    }


async def handle_admin_get_episodes(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    if int(tg_user["id"]) not in ADMIN_IDS:
        return web.json_response({"error": "forbidden"}, status=403)
    code = request.match_info["code"].strip().lower()
    item = cat.load_catalog().get(code)
    if not item or not cat.is_episodic(item):
        return web.json_response({"error": "not_found"}, status=404)
    return web.json_response(_serialize_admin_episodes(code, item))


async def handle_admin_add_episodes(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    if int(tg_user["id"]) not in ADMIN_IDS:
        return web.json_response({"error": "forbidden"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad_request"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "bad_request"}, status=400)

    code = str(body.get("code") or "").strip().lower()
    item = cat.load_catalog().get(code)
    if not item or not cat.is_episodic(item):
        return web.json_response({"error": "not_found"}, status=404)

    voice = str(body.get("voice") or "").strip() or cat.default_voice_for(item)
    if len(voice) > 32:
        return web.json_response({"error": "invalid_voice"}, status=400)

    season_raw = str(body.get("season") or "1").strip().lower().lstrip("s")
    if not season_raw.isdigit() or int(season_raw) < 1 or int(season_raw) > 999:
        return web.json_response({"error": "invalid_season"}, status=400)
    season = str(int(season_raw))

    raw_ids = str(body.get("ids") or "").strip()
    new_ids = cat.parse_episode_tokens(raw_ids)
    if not new_ids:
        return web.json_response({"error": "invalid_ids"}, status=400)

    ok, added, total_in_season, err = cat.add_episodes_to_catalog(
        code, voice, season, new_ids, strict_type=False
    )
    if not ok:
        return web.json_response({"error": err or "save_failed"}, status=400)

    notified = False
    if added > 0:
        if cat.get_tracker(code):
            cat.update_tracker_check(code, note="Обновлён из приложения", clear_snooze=True)
        want_notify = bool(body.get("notify"))
        notify_handler = request.app.get("notify_handler")
        if want_notify and notify_handler and cat.get_series_subscribers(code):
            asyncio.create_task(notify_handler(code, voice, season, added))
            notified = True

    updated = cat.load_catalog()[code]
    payload = _serialize_admin_episodes(code, updated)
    payload.update(
        {
            "added": added,
            "skipped": max(0, len(new_ids) - added),
            "total_in_season": total_in_season,
            "voice": voice,
            "season": season,
            "notified": notified,
        }
    )
    return web.json_response(payload)


async def handle_admin_delete_episode(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    if int(tg_user["id"]) not in ADMIN_IDS:
        return web.json_response({"error": "forbidden"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad_request"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "bad_request"}, status=400)

    code = str(body.get("code") or "").strip().lower()
    voice = str(body.get("voice") or "").strip()
    season = str(body.get("season") or "").strip().lower().lstrip("s")
    try:
        ep_num = int(body.get("ep_num") or 0)
    except (TypeError, ValueError):
        return web.json_response({"error": "bad_request"}, status=400)

    if not code or not voice or not season or ep_num < 1:
        return web.json_response({"error": "bad_request"}, status=400)

    ok, removed_id, err = cat.delete_episode_from_catalog(code, voice, season, ep_num)
    if not ok:
        return web.json_response({"error": err or "delete_failed"}, status=400)

    updated = cat.load_catalog().get(code)
    if not updated:
        return web.json_response({"error": "not_found"}, status=404)
    payload = _serialize_admin_episodes(code, updated)
    payload["removed_id"] = removed_id
    return web.json_response(payload)


async def handle_admin_start_forward(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    admin_id = int(tg_user["id"])
    if admin_id not in ADMIN_IDS:
        return web.json_response({"error": "forbidden"}, status=403)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad_request"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "bad_request"}, status=400)

    code = str(body.get("code") or "").strip().lower()
    item = cat.load_catalog().get(code)
    if not item or not cat.is_episodic(item):
        return web.json_response({"error": "not_found"}, status=404)

    voice = str(body.get("voice") or "").strip() or cat.default_voice_for(item)
    if len(voice) > 32:
        return web.json_response({"error": "invalid_voice"}, status=400)
    season_raw = str(body.get("season") or "1").strip().lower().lstrip("s")
    if not season_raw.isdigit() or int(season_raw) < 1 or int(season_raw) > 999:
        return web.json_response({"error": "invalid_season"}, status=400)
    season = str(int(season_raw))

    forward_handler = request.app.get("forward_handler")
    if not forward_handler:
        return web.json_response({"error": "not_configured"}, status=500)

    try:
        await forward_handler(admin_id, code, voice, season)
        return web.json_response({"ok": True})
    except TelegramForbiddenError:
        return web.json_response({"error": "need_write_access"}, status=403)
    except Exception as exc:
        logging.error("Ошибка запуска пересылки для %s: %s", code, exc)
        return web.json_response({"error": "forward_failed"}, status=500)


async def handle_check_channel_sub(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
    uid = int(tg_user["id"])
    sub_checker = request.app.get("sub_checker")
    can_watch = bool(await sub_checker(uid, True)) if sub_checker else True
    return web.json_response({"ok": True, "can_watch": can_watch})


async def start_webapp_server(
    bot: Bot,
    bot_token: str,
    bot_username: str,
    watch_handler,
    notify_handler=None,
    forward_handler=None,
    sub_checker=None,
    channel_info_getter=None,
) -> web.AppRunner:
    app = web.Application(middlewares=[noindex_middleware])
    app["bot"] = bot
    app["bot_token"] = bot_token
    app["bot_username"] = bot_username
    app["watch_handler"] = watch_handler
    app["notify_handler"] = notify_handler
    app["forward_handler"] = forward_handler
    app["sub_checker"] = sub_checker
    app["channel_info_getter"] = channel_info_getter

    app.router.add_get("/", handle_index)
    app.router.add_get("/robots.txt", handle_robots)
    app.router.add_post("/api/sub/check", handle_check_channel_sub)
    icons_dir = WEBAPP_DIR / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    app.router.add_static("/icons/", icons_dir)
    app.router.add_get("/api/bootstrap", handle_bootstrap)
    app.router.add_get("/api/poster/{code}", handle_poster)
    app.router.add_post("/api/watch", handle_watch)
    app.router.add_post("/api/fav", handle_toggle_fav)
    app.router.add_post("/api/sub", handle_toggle_sub)
    app.router.add_post("/api/rate", handle_rate)
    app.router.add_post("/api/admin/trailer", handle_admin_trailer)
    app.router.add_post("/api/admin/meta", handle_admin_meta)
    app.router.add_get("/api/admin/episodes/{code}", handle_admin_get_episodes)
    app.router.add_post("/api/admin/episodes/add", handle_admin_add_episodes)
    app.router.add_post("/api/admin/episodes/delete", handle_admin_delete_episode)
    app.router.add_post("/api/admin/episodes/forward", handle_admin_start_forward)
    app.router.add_post("/api/request", handle_request_order)
    app.router.add_post("/api/donate/star", handle_donate_star)
    app.router.add_post("/api/vip/buy", handle_vip_buy)
    app.router.add_post("/api/duo/create", handle_duo_create)
    app.router.add_post("/api/duo/join", handle_duo_join)
    app.router.add_post("/api/duo/vote", handle_duo_vote)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info("Mini App сервер запущен на 0.0.0.0:%s", port)
    return runner
