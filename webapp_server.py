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


async def start_webapp_server(bot: Bot, bot_token: str, bot_username: str) -> web.AppRunner:
    app = web.Application()
    app["bot"] = bot
    app["bot_token"] = bot_token
    app["bot_username"] = bot_username

    app.router.add_get("/", handle_index)
    app.router.add_get("/api/bootstrap", handle_bootstrap)
    app.router.add_get("/api/poster/{code}", handle_poster)
    app.router.add_post("/api/fav", handle_toggle_fav)
    app.router.add_post("/api/sub", handle_toggle_sub)
    app.router.add_post("/api/rate", handle_rate)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "3000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info("Mini App сервер запущен на 0.0.0.0:%s", port)
    return runner
Шаг 2. Создай папку webapp и файл webapp/index.html
HTML
<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>КИНОБАЗА</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {
      --bg: #0b0f17;
      --surface: #141b26;
      --surface-2: #1d2738;
      --gold: #f5b841;
      --gold-dark: #cf8d1c;
      --text: #f3f6fb;
      --muted: #8b9bb4;
      --border: rgba(255, 255, 255, 0.08);
    }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      padding-bottom: 84px;
      min-height: 100vh;
    }
    .header {
      padding: 18px 16px 10px;
      background: radial-gradient(circle at top, rgba(245, 184, 65, 0.16), transparent 72%);
      text-align: center;
    }
    .logo {
      font-size: 28px;
      font-weight: 900;
      letter-spacing: 2px;
      background: linear-gradient(180deg, #ffe291 0%, #f5b841 60%, #c88416 100%);
      -webkit-background-clip: text;
      -webkit-text-fill-color: transparent;
      margin: 0;
    }
    .subtitle { font-size: 11px; letter-spacing: 1.4px; color: var(--muted); text-transform: uppercase; margin-top: 2px; }
    .greet { text-align: left; font-size: 18px; font-weight: 700; margin: 14px 0 8px; }
    .search-box { position: relative; margin: 0 16px 12px; }
    .search-box input {
      width: 100%;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 12px 14px 12px 38px;
      color: var(--text);
      font-size: 15px;
      outline: none;
    }
    .search-box input:focus { border-color: var(--gold); }
    .search-ico { position: absolute; left: 12px; top: 50%; transform: translateY(-50%); opacity: 0.65; }
    .chips { display: flex; gap: 8px; overflow-x: auto; padding: 0 16px 12px; scrollbar-width: none; }
    .chips::-webkit-scrollbar { display: none; }
    .chip {
      flex: 0 0 auto;
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 8px 14px;
      border-radius: 999px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }
    .chip.active { background: var(--gold); color: #111; border-color: var(--gold); }
    .sec-title {
      font-size: 16px;
      font-weight: 700;
      margin: 10px 16px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .sec-count { font-size: 12px; color: var(--muted); font-weight: 500; }
    .continue-row { display: flex; gap: 10px; overflow-x: auto; padding: 0 16px 8px; scrollbar-width: none; }
    .continue-row::-webkit-scrollbar { display: none; }
    .cont-card {
      flex: 0 0 230px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 10px;
      display: flex;
      gap: 10px;
      align-items: center;
      cursor: pointer;
    }
    .cont-thumb {
      width: 48px;
      height: 64px;
      border-radius: 8px;
      background: var(--surface-2);
      overflow: hidden;
      flex-shrink: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 22px;
    }
    .cont-thumb img { width: 100%; height: 100%; object-fit: cover; }
    .cont-info { min-width: 0; flex: 1; }
    .cont-title { font-size: 14px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .cont-sub { font-size: 12px; color: var(--gold); margin-top: 3px; }
    .grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; padding: 0 16px; }
    @media (min-width: 560px) { .grid { grid-template-columns: repeat(3, 1fr); } }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      overflow: hidden;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      transition: transform 0.12s ease;
    }
    .card:active { transform: scale(0.97); }
    .poster-wrap {
      position: relative;
      width: 100%;
      aspect-ratio: 2 / 3;
      background: linear-gradient(135deg, #1d2738, #0f1520);
      display: flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
      font-size: 40px;
    }
    .poster-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .badge-left {
      position: absolute;
      top: 8px;
      left: 8px;
      background: rgba(11, 15, 23, 0.84);
      padding: 3px 7px;
      border-radius: 8px;
      font-size: 11px;
      font-weight: 700;
    }
    .badge-right {
      position: absolute;
      top: 8px;
      right: 8px;
      background: rgba(245, 184, 65, 0.94);
      color: #111;
      padding: 3px 7px;
      border-radius: 8px;
      font-size: 11px;
      font-weight: 800;
    }
    .card-body { padding: 10px; }
    .card-title {
      font-size: 14px;
      font-weight: 700;
      line-height: 1.25;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
    }
    .card-meta { font-size: 12px; color: var(--muted); margin-top: 4px; }
    .empty { text-align: center; padding: 36px 20px; color: var(--muted); }
    .profile-box { padding: 0 16px; display: flex; flex-direction: column; gap: 12px; }
    .panel { background: var(--surface); border: 1px solid var(--border); border-radius: 16px; padding: 14px; }
    .stat-row { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 10px; text-align: center; }
    .stat-pill { background: var(--surface-2); border-radius: 12px; padding: 10px 6px; }
    .stat-num { font-size: 18px; font-weight: 800; color: var(--gold); }
    .stat-lbl { font-size: 11px; color: var(--muted); margin-top: 2px; }
    .ach-item { display: flex; gap: 10px; align-items: center; padding: 8px 0; border-bottom: 1px solid var(--border); }
    .ach-item:last-child { border-bottom: none; }
    .ach-locked { opacity: 0.45; }
    .bottom-nav {
      position: fixed;
      bottom: 0;
      left: 0;
      right: 0;
      height: 68px;
      background: rgba(16, 22, 33, 0.96);
      backdrop-filter: blur(12px);
      border-top: 1px solid var(--border);
      display: flex;
      justify-content: space-around;
      align-items: center;
      z-index: 20;
    }
    .nav-btn {
      background: none;
      border: none;
      color: var(--muted);
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 3px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      padding: 6px 10px;
    }
    .nav-btn.active { color: var(--gold); }
    .nav-btn .ico { font-size: 20px; }
    .modal-bg {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.72);
      display: none;
      align-items: flex-end;
      justify-content: center;
      z-index: 50;
    }
    .modal-bg.open { display: flex; }
    .modal {
      width: 100%;
      max-width: 520px;
      background: var(--surface);
      border-top-left-radius: 22px;
      border-top-right-radius: 22px;
      border-top: 1px solid var(--border);
      padding: 18px 16px 26px;
    }
    .modal-head { display: flex; gap: 14px; }
    .modal-poster {
      width: 96px;
      height: 144px;
      border-radius: 12px;
      background: var(--surface-2);
      flex-shrink: 0;
      overflow: hidden;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 36px;
    }
    .modal-poster img { width: 100%; height: 100%; object-fit: cover; }
    .modal-info h2 { margin: 0 0 6px; font-size: 19px; line-height: 1.25; }
    .modal-tags { font-size: 13px; color: var(--muted); line-height: 1.5; }
    .modal-actions { display: flex; flex-direction: column; gap: 10px; margin-top: 16px; }
    .btn-primary {
      width: 100%;
      background: linear-gradient(180deg, #f8c659, var(--gold-dark));
      color: #111;
      border: none;
      border-radius: 14px;
      padding: 14px;
      font-size: 16px;
      font-weight: 800;
      cursor: pointer;
    }
    .btn-row { display: flex; gap: 8px; }
    .btn-sec {
      flex: 1;
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 11px 8px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }
    .btn-sec.on { border-color: var(--gold); color: var(--gold); }
    .btn-close { background: none; border: none; color: var(--muted); padding: 6px; font-size: 14px; cursor: pointer; }
  </style>
</head>
<body>
  <div class="header">
    <h1 class="logo">КИНОБАЗА</h1>
    <div class="subtitle">Твой бесплатный кинотеатр</div>
    <div class="greet" id="greet">Привет, Зритель! 🍿</div>
  </div>

  <div id="viewHome">
    <div class="search-box">
      <span class="search-ico">🔎</span>
      <input id="searchInput" type="search" placeholder="Искать фильм, сериал, шоу..." />
    </div>
    <div class="chips" id="chips">
      <button class="chip active" data-cat="all">🆕 Новинки</button>
      <button class="chip" data-cat="series">📺 Сериалы</button>
      <button class="chip" data-cat="movie">🎬 Фильмы</button>
      <button class="chip" data-cat="show">🎭 Шоу</button>
      <button class="chip" data-cat="top">🔥 Популярное</button>
    </div>
    <div id="continueBlock" style="display:none;">
      <div class="sec-title"><span>▶️ Продолжить просмотр</span></div>
      <div class="continue-row" id="continueRow"></div>
    </div>
    <div class="sec-title">
      <span id="gridTitle">Новинки каталога</span>
      <span class="sec-count" id="gridCount"></span>
    </div>
    <div class="grid" id="grid"></div>
  </div>

  <div id="viewProfile" style="display:none;"></div>

  <nav class="bottom-nav">
    <button class="nav-btn active" data-tab="home"><span class="ico">🏠</span>Главная</button>
    <button class="nav-btn" data-tab="fav"><span class="ico">❤️</span>Избранное</button>
    <button class="nav-btn" data-tab="subs"><span class="ico">🔔</span>Подписки</button>
    <button class="nav-btn" data-tab="profile"><span class="ico">👤</span>Профиль</button>
  </nav>

  <div class="modal-bg" id="modalBg">
    <div class="modal" id="modalBody"></div>
  </div>

  <script>
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg) { tg.ready(); tg.expand(); tg.setHeaderColor("#0b0f17"); }
    const initData = tg ? (tg.initData || "") : "";

    let state = { bot_username: "", profile: null, continue: [], items: [], tab: "home", cat: "all", q: "" };
    const iconOf = (t) => t === "movie" ? "🎬" : (t === "show" ? "🎭" : "📺");
    const kindOf = (t) => t === "movie" ? "Фильм" : (t === "show" ? "Шоу" : "Сериал");
    const esc = (s) => String(s || "").replace(/[&<>"']/g, m => ({ "&":"&","<":"<",">":">",'"':""","'":"'" }[m]));

    async function api(url, opts = {}) {
      const res = await fetch(url, {
        ...opts,
        headers: { "Content-Type": "application/json", "X-Telegram-Init-Data": initData, ...(opts.headers || {}) }
      });
      if (!res.ok) throw new Error("HTTP " + res.status);
      return res.json();
    }

    function openInBot(startParam) {
      const link = `https://t.me/${state.bot_username}?start=${startParam}`;
      if (tg && tg.openTelegramLink) {
        tg.openTelegramLink(link);
        tg.close();
      } else {
        window.open(link, "_blank");
      }
    }

    function renderContinue() {
      const box = document.getElementById("continueBlock");
      const row = document.getElementById("continueRow");
      if (state.tab !== "home" || state.q || !state.continue.length) {
        box.style.display = "none";
        return;
      }
      box.style.display = "block";
      row.innerHTML = state.continue.map(c => `
        <div class="cont-card" onclick="openModal('${c.code}')">
          <div class="cont-thumb">${c.has_poster ? `<img src="/api/poster/${c.code}" loading="lazy">` : iconOf(c.type)}</div>
          <div class="cont-info">
            <div class="cont-title">${esc(c.title)}</div>
            <div class="cont-sub">${esc(c.subtitle)}</div>
          </div>
        </div>
      `).join("");
    }

    function renderGrid() {
      const grid = document.getElementById("grid");
      const titleEl = document.getElementById("gridTitle");
      const countEl = document.getElementById("gridCount");
      let list = [...state.items];

      if (state.tab === "fav") {
        list = list.filter(i => i.is_fav);
        titleEl.textContent = "❤️ Избранное";
      } else if (state.tab === "subs") {
        list = list.filter(i => i.is_sub);
        titleEl.textContent = "🔔 Мои подписки";
      } else {
        if (state.cat === "top") {
          list.sort((a, b) => b.views - a.views);
          titleEl.textContent = "🔥 Популярное";
        } else if (state.cat !== "all") {
          list = list.filter(i => i.type === state.cat);
          titleEl.textContent = state.cat === "series" ? "📺 Сериалы" : (state.cat === "movie" ? "🎬 Фильмы" : "🎭 Шоу");
        } else {
          titleEl.textContent = "🆕 Новинки каталога";
        }
      }

      const q = state.q.trim().toLowerCase();
      if (q) {
        list = list.filter(i => i.title.toLowerCase().includes(q) || i.code.includes(q) || String(i.year || "").includes(q));
        titleEl.textContent = `🔎 Поиск: ${state.q}`;
      }

      countEl.textContent = `${list.length} шт.`;
      if (!list.length) {
        grid.innerHTML = `<div class="empty" style="grid-column:1/-1">Здесь пока пусто.<br><button class="btn-primary" style="margin-top:12px;max-width:240px;" onclick="openInBot('menu')">Открыть меню в боте</button></div>`;
        return;
      }

      grid.innerHTML = list.map(i => `
        <div class="card" onclick="openModal('${i.code}')">
          <div class="poster-wrap">
            ${i.has_poster ? `<img src="/api/poster/${i.code}" loading="lazy">` : iconOf(i.type)}
            <div class="badge-left">${iconOf(i.type)} ${i.year || kindOf(i.type)}</div>
            ${i.likes ? `<div class="badge-right">👍 ${i.likes}</div>` : ""}
          </div>
          <div class="card-body">
            <div class="card-title">${esc(i.title)}</div>
            <div class="card-meta">${i.episodes ? `${i.episodes} ${i.type === "show" ? "вып." : "сер."}` : "Фильм"}</div>
          </div>
        </div>
      `).join("");
    }

    function renderProfile() {
      const el = document.getElementById("viewProfile");
      const p = state.profile;
      if (!p) {
        el.innerHTML = `<div class="empty">Откройте приложение внутри Telegram, чтобы увидеть профиль и ачивки.</div>`;
        return;
      }
      el.innerHTML = `
        <div class="profile-box">
          <div class="panel">
            <div style="font-size:18px;font-weight:800;">${esc(p.name)}</div>
            <div style="color:var(--gold);font-weight:700;margin-top:4px;">${esc(p.rank_name)}</div>
            <div style="font-size:12px;color:var(--muted);margin-top:2px;">${esc(p.rank_next)}</div>
            <div class="stat-row">
              <div class="stat-pill"><div class="stat-num">${p.movies}</div><div class="stat-lbl">🎬 Фильмы</div></div>
              <div class="stat-pill"><div class="stat-num">${p.series}</div><div class="stat-lbl">📺 Сериалы</div></div>
              <div class="stat-pill"><div class="stat-num">${p.shows}</div><div class="stat-lbl">🎭 Шоу</div></div>
            </div>
          </div>
          <div class="panel">
            <div style="font-weight:700;margin-bottom:6px;">🏅 Ачивки</div>
            ${p.achievements.map(a => `
              <div class="ach-item ${a.unlocked ? "" : "ach-locked"}">
                <div style="font-size:24px;">${a.unlocked ? a.emoji : "🔒"}</div>
                <div>
                  <div style="font-weight:700;font-size:14px;">${esc(a.title)}</div>
                  <div style="font-size:12px;color:var(--muted);">${esc(a.desc)}</div>
                </div>
              </div>
            `).join("")}
          </div>
          <button class="btn-primary" onclick="openInBot('menu')">🎬 Открыть полное меню в боте</button>
        </div>
      `;
    }

    function render() {
      const isProf = state.tab === "profile";
      document.getElementById("viewHome").style.display = isProf ? "none" : "block";
      document.getElementById("viewProfile").style.display = isProf ? "block" : "none";
      document.getElementById("chips").style.display = state.tab === "home" ? "flex" : "none";
      if (isProf) renderProfile();
      else { renderContinue(); renderGrid(); }
    }

    function openModal(code) {
      const item = state.items.find(i => i.code === code);
      if (!item) return;
      const body = document.getElementById("modalBody");
      const isEpisodic = item.type !== "movie";
      body.innerHTML = `
        <div class="modal-head">
          <div class="modal-poster">${item.has_poster ? `<img src="/api/poster/${item.code}">` : iconOf(item.type)}</div>
          <div class="modal-info">
            <h2>${esc(item.title)}</h2>
            <div class="modal-tags">
              ${iconOf(item.type)} ${kindOf(item.type)}${item.year ? ` · ${item.year}` : ""}<br>
              ${isEpisodic ? `Доступно: ${item.episodes} ${item.type === "show" ? "вып." : "сер."}<br>` : ""}
              👁 Просмотров: ${item.views}
            </div>
          </div>
        </div>
        <div class="modal-actions">
          <button class="btn-primary" onclick="openInBot('${item.code}')">▶️ Смотреть в боте</button>
          <div class="btn-row">
            <button class="btn-sec ${item.my_vote === 1 ? "on" : ""}" onclick="doRate('${item.code}', 1)">👍 ${item.likes}</button>
            <button class="btn-sec ${item.my_vote === -1 ? "on" : ""}" onclick="doRate('${item.code}', -1)">👎 ${item.dislikes}</button>
            <button class="btn-sec ${item.is_fav ? "on" : ""}" onclick="doFav('${item.code}')">${item.is_fav ? "❤️ В избр." : "🤍 В избр."}</button>
          </div>
          ${isEpisodic ? `<button class="btn-sec ${item.is_sub ? "on" : ""}" onclick="doSub('${item.code}')">${item.is_sub ? "🔕 Отписаться от новых серий" : "🔔 Уведомить о новых сериях"}</button>` : ""}
          <button class="btn-close" onclick="closeModal()">Закрыть</button>
        </div>
      `;
      document.getElementById("modalBg").classList.add("open");
    }

    function closeModal() { document.getElementById("modalBg").classList.remove("open"); }
    document.getElementById("modalBg").addEventListener("click", (e) => { if (e.target.id === "modalBg") closeModal(); });

    async function doFav(code) {
      const res = await api("/api/fav", { method: "POST", body: JSON.stringify({ code }) });
      const it = state.items.find(i => i.code === code);
      if (it) it.is_fav = res.is_fav;
      openModal(code); render();
    }
    async function doSub(code) {
      const res = await api("/api/sub", { method: "POST", body: JSON.stringify({ code }) });
      const it = state.items.find(i => i.code === code);
      if (it) it.is_sub = res.is_sub;
      openModal(code); render();
    }
    async function doRate(code, vote) {
      const res = await api("/api/rate", { method: "POST", body: JSON.stringify({ code, vote }) });
      const it = state.items.find(i => i.code === code);
      if (it) { it.likes = res.likes; it.dislikes = res.dislikes; it.my_vote = res.my_vote; }
      openModal(code); render();
    }

    document.getElementById("searchInput").addEventListener("input", (e) => { state.q = e.target.value; render(); });
    document.querySelectorAll(".chip").forEach(btn => btn.addEventListener("click", () => {
      document.querySelectorAll(".chip").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      state.cat = btn.dataset.cat;
      render();
    }));
    document.querySelectorAll(".nav-btn").forEach(btn => btn.addEventListener("click", () => {
      document.querySelectorAll(".nav-btn").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      state.tab = btn.dataset.tab;
      render();
    }));

    (async () => {
      try {
        const data = await api("/api/bootstrap");
        state.bot_username = data.bot_username;
        state.profile = data.profile;
        state.continue = data.continue || [];
        state.items = data.items || [];
        if (state.profile && state.profile.name) {
          document.getElementById("greet").textContent = `Привет, ${state.profile.name}! 🍿`;
        }
        render();
      } catch (err) {
        document.getElementById("grid").innerHTML = `<div class="empty" style="grid-column:1/-1">Не удалось загрузить каталог. Попробуйте перезапустить приложение.</div>`;
      }
    })();
  </script>
</body>
</html>