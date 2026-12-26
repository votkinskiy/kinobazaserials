import hashlib
import hmac
import io
import json
import logging
import os
from collections import OrderedDict
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram import Bot
from aiohttp import web

import catalog as cat

WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
POSTER_CACHE: OrderedDict[str, bytes] = OrderedDict()
POSTER_CACHE_MAX = 150


def verify_init_data(init_data: str, bot_token: str) -> dict | None:
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    except ValueError:
        return None
    received_hash = pairs.pop("hash", None)
    if not received_hash:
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


def _get_user_from_request(request: web.Request) -> dict | None:
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    return verify_init_data(init_data, request.app["bot_token"])


async def handle_index(request: web.Request) -> web.StreamResponse:
    index_file = WEBAPP_DIR / "index.html"
    if not index_file.exists():
        return web.Response(text="webapp/index.html не найден", status=404)
    return web.FileResponse(index_file)


async def handle_bootstrap(request: web.Request) -> web.Response:
    tg_user = _get_user_from_request(request)
    user_id = int(tg_user["id"]) if (tg_user and "id" in tg_user) else None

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
            subtitle = "Фильм"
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
        profile = {
            "id": user_id,
            "name": tg_user.get("first_name") or cat.get_user_name(user_id),
            "rank_name": st["rank_name"],
            "rank_next": st["rank_next"],
            "total": st["total"],
            "movies": st["movies"],
            "series": st["series"],
            "shows": st["shows"],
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
            "profile": profile,
            "continue": continue_list,
            "items": items,
        }
    )


async def handle_watch(request: web.Request) -> web.Response:
    """Мгновенно отправляет фильм или меню серий в чат без нажатия Start."""
    tg_user = _get_user_from_request(request)
    if not tg_user or "id" not in tg_user:
        return web.json_response({"error": "unauthorized"}, status=401)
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
    except Exception as exc:
        logging.error("Ошибка отправки %s пользователю %s: %s", code, tg_user["id"], exc)
        return web.json_response({"error": "send_failed"}, status=500)


async def handle_poster(request: web.Request) -> web.Response:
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


async def start_webapp_server(
    bot: Bot, bot_token: str, bot_username: str, watch_handler
) -> web.AppRunner:
    app = web.Application()
    app["bot"] = bot
    app["bot_token"] = bot_token
    app["bot_username"] = bot_username
    app["watch_handler"] = watch_handler

    app.router.add_get("/", handle_index)
    app.router.add_get("/api/bootstrap", handle_bootstrap)
    app.router.add_get("/api/poster/{code}", handle_poster)
    app.router.add_post("/api/watch", handle_watch)
    app.router.add_post("/api/fav", handle_toggle_fav)
    app.router.add_post("/api/sub", handle_toggle_sub)
    app.router.add_post("/api/rate", handle_rate)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info("Mini App сервер запущен на 0.0.0.0:%s", port)
    return runner