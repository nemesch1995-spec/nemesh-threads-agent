# ═══════════════════════════════════════════════════════════════
# NEMESH THREADS-АГЕНТ — автопостинг у Threads з підтвердженням
# v5: + третій слот (13:00) під кейси, кнопка "Пропустити наступний слот",
#     авто-пропуск слоту, якщо Артем сам публікував у Threads останні 3 год.
# v4: + постійне меню внизу (кнопка "Опублікувати зараз" / "Статус"),
#     поверх v3 ("Пропустити назавжди").
# Статистику/аналітику бот навмисно НЕ тягне з Threads API — аналіз
# постів робимо вручну, щоб не робити зайвих запитів до Meta API.
#
# БЕЗПЕКА: фото хостяться на власному домені агента (Railway), у Threads
# іде чисте посилання. Токен бота ніде не світиться.
#
# Логіка:
#   1. Читає банк тем із GitHub (сирий .md файл)
#   2. Бере наступну неопубліковану і непропущену тему
#   3. Шле Артему в Telegram: 👍 / 📷 Додати фото / ✍️ / ❌ / ⏭ Пропустити
#   4. Після 👍 — публікує в Threads (текст, фото або карусель)
#   5. Веде лічильник, попереджає коли лишилось ≤3 теми
#   6. Розклад: 3 пости/день (Київ): 10:00 і 18:00 звичайні теми,
#      13:00 кейси (пости з рядком "# кейс" у банку)
#   7. Внизу завжди меню: можна будь-коли вручну підтягнути наступний
#      пост із банку, не чекаючи розкладу (той самий пост просто
#      йде в обробку як завжди і позначається опублікованим).
# ═══════════════════════════════════════════════════════════════

import logging
import os
import re
import time
import uuid
import json
import mimetypes
import threading
import sqlite3
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, time as dt_time
from zoneinfo import ZoneInfo

import requests
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("threads-agent")
# httpx пише в лог повні URL запитів до Telegram, а в них токен бота. Глушимо.
logging.getLogger("httpx").setLevel(logging.WARNING)

# ───────────────────────────────────────────────
# КОНФІГ (усе з env-змінних Railway, нічого в коді)
# ───────────────────────────────────────────────

TELEGRAM_TOKEN       = os.getenv("TELEGRAM_TOKEN")
OWNER_CHAT_ID        = int(os.getenv("OWNER_CHAT_ID", "0"))
THREADS_ACCESS_TOKEN = os.getenv("THREADS_ACCESS_TOKEN")
BANK_URL             = os.getenv("BANK_URL", "")

# Публічний домен агента (Railway → Settings → Networking → Generate Domain).
# Напр. https://nemesh-threads-agent-production.up.railway.app
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
if not PUBLIC_BASE_URL and os.getenv("RAILWAY_PUBLIC_DOMAIN"):
    PUBLIC_BASE_URL = "https://" + os.getenv("RAILWAY_PUBLIC_DOMAIN").rstrip("/")

POST_HOUR_1 = int(os.getenv("POST_HOUR_1", "10"))
POST_HOUR_2 = int(os.getenv("POST_HOUR_2", "18"))
# Слот для кейсів. Порожнє значення або "off" вимикає третій пост.
_h3 = os.getenv("POST_HOUR_3", "13").strip().lower()
POST_HOUR_3 = int(_h3) if _h3.isdigit() else None
# Якщо в Threads був пост (свій чи ручний) менше ніж N год тому, слот пропускається.
TZ = ZoneInfo("Europe/Kyiv")

LOW_BANK_THRESHOLD = 3
THREADS_MAX_LEN = 500
MAX_PHOTOS = 10

GRAPH = "https://graph.threads.net/v1.0"

DATA_DIR = os.getenv("DATA_DIR", "/data")
if not os.path.isdir(DATA_DIR):
    DATA_DIR = "."
DB_PATH = os.path.join(DATA_DIR, "threads_agent.db")
IMAGES_DIR = os.path.join(DATA_DIR, "images")
os.makedirs(IMAGES_DIR, exist_ok=True)

WEB_PORT = int(os.getenv("PORT", "8080"))

THREADS_USER_ID = None

# Текст кнопок постійного меню (reply-клавіатура, не inline і не команда)
BTN_POST_NOW = "📨 Опублікувати зараз"
BTN_STATUS = "📊 Статус"
BTN_SKIP_SLOT = "⏸ Пропустити наступний слот"

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [[KeyboardButton(BTN_POST_NOW)], [KeyboardButton(BTN_SKIP_SLOT)], [KeyboardButton(BTN_STATUS)]],
    resize_keyboard=True,
    is_persistent=True,
)


# ───────────────────────────────────────────────
# МІНІ-СЕРВЕР ДЛЯ ФОТО (роздає /img/<файл> з тому)
# ───────────────────────────────────────────────

class ImgHandler(BaseHTTPRequestHandler):
    def _serve(self, head_only=False):
        if self.path == "/" or self.path == "/health":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
            return
        if self.path.startswith("/img/"):
            name = os.path.basename(self.path[len("/img/"):].split("?")[0])
            fp = os.path.join(IMAGES_DIR, name)
            if os.path.isfile(fp):
                ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
                with open(fp, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                if not head_only:
                    self.wfile.write(data)
                return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._serve()

    def do_HEAD(self):
        # Meta перед завантаженням фото інколи робить HEAD; без нього був 501
        self._serve(head_only=True)

    def log_message(self, *args):
        pass  # не засмічуємо логи


def start_img_server():
    srv = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), ImgHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    logger.info(f"Фото-сервер запущено на порту {WEB_PORT}")


# ───────────────────────────────────────────────
# БАЗА (пам'ять)
# ───────────────────────────────────────────────

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS published(hash TEXT PRIMARY KEY, ts TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS skipped(hash TEXT PRIMARY KEY, ts TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT)")
    return conn


def state_get(key, default=None):
    conn = db()
    row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    conn.close()
    return row[0] if row else default


def state_set(key, value):
    conn = db()
    conn.execute("INSERT OR REPLACE INTO state(key,value) VALUES(?,?)", (key, str(value)))
    conn.commit()
    conn.close()


def state_del(key):
    conn = db()
    conn.execute("DELETE FROM state WHERE key=?", (key,))
    conn.commit()
    conn.close()


def is_published(text_hash):
    conn = db()
    row = conn.execute("SELECT 1 FROM published WHERE hash=?", (text_hash,)).fetchone()
    conn.close()
    return row is not None


def mark_published(text_hash):
    conn = db()
    conn.execute("INSERT OR REPLACE INTO published(hash,ts) VALUES(?,?)",
                 (text_hash, datetime.now(TZ).isoformat()))
    conn.commit()
    conn.close()


def is_skipped(text_hash):
    conn = db()
    row = conn.execute("SELECT 1 FROM skipped WHERE hash=?", (text_hash,)).fetchone()
    conn.close()
    return row is not None


def mark_skipped(text_hash):
    conn = db()
    conn.execute("INSERT OR REPLACE INTO skipped(hash, ts) VALUES(?,?)",
                 (text_hash, datetime.now(TZ).isoformat()))
    conn.commit()
    conn.close()


def skipped_count():
    conn = db()
    n = conn.execute("SELECT COUNT(*) FROM skipped").fetchone()[0]
    conn.close()
    return n


def post_hash(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


# --- допоміжне: список фото поточного поста (URL + локальні шляхи) ---

def get_pending_images():
    raw = state_get("pending_images")
    return json.loads(raw) if raw else []


def set_pending_images(items):
    state_set("pending_images", json.dumps(items))


def clear_pending():
    for key in ("pending_hash", "pending_text", "await_edit",
                "await_photos", "pending_images"):
        state_del(key)


def cleanup_image_files():
    for it in get_pending_images():
        try:
            if it.get("path") and os.path.isfile(it["path"]):
                os.remove(it["path"])
        except Exception:
            pass


# ───────────────────────────────────────────────
# БАНК ТЕМ
# ───────────────────────────────────────────────

HINTS = {}  # post_hash -> підказка «# фото: ...» з банку


def fetch_bank():
    if not BANK_URL:
        return []
    try:
        r = requests.get(BANK_URL, timeout=20)
        r.raise_for_status()
        raw = r.text
    except Exception as e:
        logger.error(f"Не вдалось завантажити банк: {e}")
        return []
    posts = []
    for chunk in re.split(r"(?m)^\s*---+\s*$", raw):
        kind = "case" if re.search(r"(?mi)^\s*#\s*кейс", chunk) else "general"
        lines = [ln for ln in chunk.splitlines() if not ln.strip().startswith("#")]
        text = "\n".join(lines).strip()
        if text:
            posts.append((text, kind))
            m = re.search(r"(?mi)^\s*#\s*(?:фото|порада:\s*фото)\s*:?\s*(.*)$", chunk)
            if m:
                HINTS[post_hash(text)] = m.group(1).strip() or "додай картинку"
    return posts


def next_unpublished(kind=None):
    """Наступна тема потрібного типу ("case"/"general"). Якщо такого типу
       не лишилось, бере будь-яку, щоб слот не простоював."""
    fresh = [(t, k) for t, k in fetch_bank()
             if not is_published(post_hash(t)) and not is_skipped(post_hash(t))]
    for t, k in fresh:
        if kind is None or k == kind:
            return t, post_hash(t)
    if fresh and kind != "general":  # звичайні закінчились: кейс замість них не підсовуємо
        return fresh[0][0], post_hash(fresh[0][0])
    return None, None


def is_case_hash(h):
    return any(k == "case" and post_hash(t) == h for t, k in fetch_bank())


def case_offered_today():
    """Кейс уже був сьогодні: запропонований або опублікований (байдуже, чи Артем його пропустив)."""
    return state_get("last_case_date") == datetime.now(TZ).date().isoformat()


def slot_kind(kind=None):
    """Кейс рівно раз на день: у слот 13:00, а якщо той минув без кейсу, то в наступному.
       Усе інше (і все після «Пропустити») бере звичайні теми."""
    if POST_HOUR_3 is None:
        return kind
    if case_offered_today():
        return "general"
    if kind == "case" or datetime.now(TZ).hour > POST_HOUR_3:
        return "case"
    return "general"


def remaining_count(kind=None):
    return sum(
        1 for t, k in fetch_bank()
        if (kind is None or k == kind)
        and not is_published(post_hash(t)) and not is_skipped(post_hash(t))
    )


# ───────────────────────────────────────────────
# THREADS API
# ───────────────────────────────────────────────

def get_threads_user_id():
    global THREADS_USER_ID
    if THREADS_USER_ID:
        return THREADS_USER_ID
    r = requests.get(f"{GRAPH}/me",
                     params={"fields": "id,username", "access_token": THREADS_ACCESS_TOKEN},
                     timeout=20)
    r.raise_for_status()
    data = r.json()
    THREADS_USER_ID = data["id"]
    logger.info(f"Threads user: @{data.get('username')} (id={THREADS_USER_ID})")
    return THREADS_USER_ID


def slot_hours():
    return sorted(h for h in (POST_HOUR_1, POST_HOUR_3, POST_HOUR_2) if h is not None)


def next_slot_hour():
    now = datetime.now(TZ)
    for h in slot_hours():
        if h > now.hour:
            return h
    return slot_hours()[0]


def _publish_container(uid, creation_id):
    """Публікує контейнер із кількома спробами (медіа інколи готується не миттєво)."""
    last = ""
    for attempt in range(4):
        r = requests.post(f"{GRAPH}/{uid}/threads_publish",
                          params={"access_token": THREADS_ACCESS_TOKEN,
                                  "creation_id": creation_id}, timeout=30)
        if r.ok:
            return r.json()["id"]
        last = r.text
        time.sleep(4)
    raise RuntimeError(f"publish не вдався: {last}")


def _wait_finished(ids, tries=8):
    """Чекає, поки Threads завантажить усі фото каруселі (статус FINISHED)."""
    for _ in range(tries):
        states = []
        for cid in ids:
            try:
                r = requests.get(f"{GRAPH}/{cid}",
                                 params={"fields": "status", "access_token": THREADS_ACCESS_TOKEN},
                                 timeout=15)
                states.append(r.json().get("status") if r.ok else None)
            except Exception:
                states.append(None)
        if all(st == "FINISHED" for st in states):
            return
        time.sleep(3)


def publish_to_threads(text, image_urls=None):
    """Публікує пост. image_urls: [] текст, [1] фото, [2..10] карусель.
       Повертає (True, url) або (False, помилка)."""
    image_urls = image_urls or []
    try:
        uid = get_threads_user_id()

        if not image_urls:
            params = {"access_token": THREADS_ACCESS_TOKEN, "media_type": "TEXT", "text": text}
            r1 = requests.post(f"{GRAPH}/{uid}/threads", params=params, timeout=30)
            r1.raise_for_status()
            creation_id = r1.json()["id"]

        elif len(image_urls) == 1:
            params = {"access_token": THREADS_ACCESS_TOKEN, "media_type": "IMAGE",
                      "image_url": image_urls[0], "text": text}
            r1 = requests.post(f"{GRAPH}/{uid}/threads", params=params, timeout=30)
            r1.raise_for_status()
            creation_id = r1.json()["id"]

        else:
            child_ids = []
            for url in image_urls[:MAX_PHOTOS]:
                rc = requests.post(f"{GRAPH}/{uid}/threads",
                                   params={"access_token": THREADS_ACCESS_TOKEN,
                                           "media_type": "IMAGE",
                                           "is_carousel_item": "true",
                                           "image_url": url}, timeout=30)
                rc.raise_for_status()
                child_ids.append(rc.json()["id"])
                time.sleep(1)
            _wait_finished(child_ids)
            rp = requests.post(f"{GRAPH}/{uid}/threads",
                               params={"access_token": THREADS_ACCESS_TOKEN,
                                       "media_type": "CAROUSEL",
                                       "children": ",".join(child_ids),
                                       "text": text}, timeout=30)
            rp.raise_for_status()
            creation_id = rp.json()["id"]

        media_id = _publish_container(uid, creation_id)

        url = "https://www.threads.net/@_nemesh_artem_"
        try:
            r3 = requests.get(f"{GRAPH}/{media_id}",
                              params={"fields": "permalink",
                                      "access_token": THREADS_ACCESS_TOKEN}, timeout=15)
            if r3.ok and "permalink" in r3.json():
                url = r3.json()["permalink"]
        except Exception:
            pass
        return True, url

    except Exception as e:
        detail = ""
        try:
            err = e.response.json().get("error", {})  # type: ignore
            detail = err.get("error_user_msg") or err.get("message", "")
            logger.error(f"Помилка публікації: code={err.get('code')} "
                         f"subcode={err.get('error_subcode')} msg={err.get('message')} "
                         f"user={err.get('error_user_msg')} url={getattr(e.response, 'url', '')[:80]}")
        except Exception:
            detail = str(e)
            logger.error(f"Помилка публікації: {detail}")
        return False, detail


def refresh_token():
    global THREADS_ACCESS_TOKEN
    try:
        r = requests.get(f"{GRAPH}/refresh_access_token",
                         params={"grant_type": "th_refresh_token",
                                 "access_token": THREADS_ACCESS_TOKEN}, timeout=20)
        r.raise_for_status()
        new_token = r.json().get("access_token")
        if new_token:
            THREADS_ACCESS_TOKEN = new_token
            state_set("access_token", new_token)
            logger.info("Токен Threads оновлено.")
    except Exception as e:
        logger.error(f"Не вдалось оновити токен: {e}")


# ───────────────────────────────────────────────
# ПУБЛІКАЦІЯ ПОТОЧНОГО ПОСТА (загальний шлях)
# ───────────────────────────────────────────────

async def publish_pending(bot, text_override=None):
    """Публікує поточний pending-пост із зібраними фото. Чистить стан."""
    h = state_get("pending_hash")
    text = text_override if text_override is not None else state_get("pending_text")
    urls = [it["url"] for it in get_pending_images()]

    ok, res = publish_to_threads(text, urls)
    if ok:
        if h:
            mark_published(h)
            if is_case_hash(h):
                state_set("last_case_date", datetime.now(TZ).date().isoformat())
        cleanup_image_files()
        clear_pending()
        suffix = f" з {len(urls)} фото" if urls else ""
        await bot.send_message(OWNER_CHAT_ID, f"✅ Опубліковано{suffix}!\n{res}")
    else:
        await bot.send_message(OWNER_CHAT_ID, f"❌ Не вийшло опублікувати:\n{res}")


# ───────────────────────────────────────────────
# TELEGRAM — клавіатури
# ───────────────────────────────────────────────

def approval_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👍 Опублікувати", callback_data="approve"),
         InlineKeyboardButton("📷 Додати фото", callback_data="addphoto")],
        [InlineKeyboardButton("✍️ Переписати", callback_data="rewrite"),
         InlineKeyboardButton("❌ Скасувати", callback_data="cancel")],
        [InlineKeyboardButton("⏭ Пропустити назавжди", callback_data="skip")],
    ])


def photos_keyboard():
    n = len(get_pending_images())
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(f"✅ Опублікувати з фото ({n})", callback_data="donephotos"),
        InlineKeyboardButton("❌ Скасувати", callback_data="cancel"),
    ]])


async def send_for_approval(app, text, h):
    clear_pending()
    state_set("pending_hash", h)
    state_set("pending_text", text)

    left = remaining_count()
    header = (f"📝 <b>Пост на сьогодні</b>  ·  у банку лишилось: {left} "
              f"(кейсів {remaining_count('case')})\n\n")
    hint = HINTS.get(h)
    if hint:
        import html as _html
        header += f"📷 <i>Підказка до фото: {_html.escape(hint)}</i>\n\n"
    await app.bot.send_message(chat_id=OWNER_CHAT_ID, text=header + text,
                               parse_mode="HTML", reply_markup=approval_keyboard())

    if left <= LOW_BANK_THRESHOLD:
        await app.bot.send_message(
            chat_id=OWNER_CHAT_ID,
            text=f"⚠️ Банк тем майже порожній ({left} лишилось). "
                 f"Час згенерувати нові й оновити temy.md у GitHub.")


# ───────────────────────────────────────────────
# ПЛАНОВИЙ ЗАПУСК (а також ручний — з меню чи /post)
# ───────────────────────────────────────────────

async def do_scheduled_post(app, kind=None):
    if state_get("pending_hash"):
        logger.info("Попередній пост ще не підтверджено, нагадую замість тиші.")
        pending_text = state_get("pending_text") or ""
        await app.bot.send_message(
            OWNER_CHAT_ID,
            "⏳ У мене досі є пост, що чекає твого рішення. Обери дію нижче, "
            "і я одразу запропоную наступний:\n\n" + pending_text,
            reply_markup=approval_keyboard())
        return
    want = slot_kind(kind)
    text, h = next_unpublished(want)
    if not text and want == "general" and remaining_count():
        await app.bot.send_message(OWNER_CHAT_ID,
            "📭 Звичайні теми в банку закінчились, лишились тільки кейси (вони йдуть раз на день). Потрібен новий банк.")
        return
    if not text:
        await app.bot.send_message(OWNER_CHAT_ID,
            "📭 Банк тем порожній. Онови temy.md у GitHub.")
        return
    if len(text) > THREADS_MAX_LEN:
        await app.bot.send_message(OWNER_CHAT_ID,
            f"⚠️ Тема задовга ({len(text)}/{THREADS_MAX_LEN}). Скороти в банку:\n\n{text}")
        return
    await send_for_approval(app, text, h)
    if is_case_hash(h):  # рахуємо кейс уже за пропозицію, інакше після «Пропустити» прийде ще один
        state_set("last_case_date", datetime.now(TZ).date().isoformat())


async def job_scheduled_post(ctx: ContextTypes.DEFAULT_TYPE):
    slot = ctx.job.data or {}
    hour, kind = slot.get("hour"), slot.get("kind")

    # 1) Артем попросив пропустити цей слот
    if state_get("skip_next_slot") == "1":
        state_del("skip_next_slot")
        await ctx.bot.send_message(
            OWNER_CHAT_ID,
            f"⏸ Пропустив слот {hour}:00, як ти просив. Наступний о {next_slot_hour()}:00.",
            reply_markup=MAIN_KEYBOARD)
        return

    # Сам бот слоти більше не пропускає: пропускати вирішує лише Артем
    # (кнопка «⏸ Пропустити наступний слот» або «⏭ Пропустити назавжди» під постом).

    await do_scheduled_post(ctx.application, kind)


async def job_refresh_token(ctx: ContextTypes.DEFAULT_TYPE):
    refresh_token()


async def job_send_menu(ctx: ContextTypes.DEFAULT_TYPE):
    """Надсилає постійне меню внизу одразу після старту бота, щоб воно
       завжди було під рукою, навіть після передеплою."""
    try:
        await ctx.bot.send_message(
            OWNER_CHAT_ID,
            "Меню активне ⬇️ Можна будь-коли підтягнути наступний пост вручну, "
            "не чекаючи розкладу.",
            reply_markup=MAIN_KEYBOARD)
    except Exception as e:
        logger.error(f"Не вдалось надіслати меню: {e}")


# ───────────────────────────────────────────────
# ОБРОБКА КНОПОК (inline, під конкретним постом)
# ───────────────────────────────────────────────

async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.message.chat_id != OWNER_CHAT_ID:
        return

    action = q.data
    if not state_get("pending_hash"):
        await q.edit_message_reply_markup(reply_markup=None)
        await ctx.bot.send_message(OWNER_CHAT_ID, "Цей пост уже оброблено.")
        return

    if action == "approve":
        await q.edit_message_reply_markup(reply_markup=None)
        await publish_pending(ctx.bot)

    elif action == "addphoto":
        if not PUBLIC_BASE_URL:
            await ctx.bot.send_message(OWNER_CHAT_ID,
                "⚠️ Фото поки недоступні: не задано PUBLIC_BASE_URL у Railway.")
            return
        state_set("await_photos", "1")
        await q.edit_message_reply_markup(reply_markup=None)
        await ctx.bot.send_message(
            OWNER_CHAT_ID,
            f"📷 Кидай фото (до {MAX_PHOTOS}). Коли все — натисни кнопку нижче.",
            reply_markup=photos_keyboard())

    elif action == "donephotos":
        state_del("await_photos")
        await q.edit_message_reply_markup(reply_markup=None)
        if not get_pending_images():
            await ctx.bot.send_message(OWNER_CHAT_ID,
                "Фото не додано. Публікую текстом.")
        await publish_pending(ctx.bot)

    elif action == "rewrite":
        state_set("await_edit", "1")
        await q.edit_message_reply_markup(reply_markup=None)
        await ctx.bot.send_message(OWNER_CHAT_ID,
            "✍️ Надішли свій варіант тексту наступним повідомленням.")

    elif action == "cancel":
        cleanup_image_files()
        clear_pending()
        await q.edit_message_reply_markup(reply_markup=None)
        await ctx.bot.send_message(OWNER_CHAT_ID, "🚫 Скасовано. Тема лишилась у банку.")

    elif action == "skip":
        h = state_get("pending_hash")
        if h:
            mark_skipped(h)
        cleanup_image_files()
        clear_pending()
        await q.edit_message_reply_markup(reply_markup=None)
        await ctx.bot.send_message(OWNER_CHAT_ID,
            "⏭ Пропущено назавжди, цю тему більше не запропоную. Шукаю наступну…")
        await do_scheduled_post(ctx.application)


# ───────────────────────────────────────────────
# ПОСТІЙНЕ МЕНЮ ВНИЗУ (reply-клавіатура)
# ───────────────────────────────────────────────

async def on_menu_post_now(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != OWNER_CHAT_ID:
        return
    await do_scheduled_post(ctx.application)


async def on_menu_skip_slot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != OWNER_CHAT_ID:
        return
    h = next_slot_hour()
    if state_get("skip_next_slot") == "1":
        state_del("skip_next_slot")
        await update.message.reply_text(
            f"▶️ Добре, пропуск скасовано. Слот {h}:00 спрацює як звичайно.",
            reply_markup=MAIN_KEYBOARD)
    else:
        state_set("skip_next_slot", "1")
        await update.message.reply_text(
            f"⏸ Пропущу найближчий слот ({h}:00). Тема не згорить, далі все як звичайно. "
            f"Натисни ще раз, щоб скасувати пропуск.",
            reply_markup=MAIN_KEYBOARD)


async def on_menu_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != OWNER_CHAT_ID:
        return
    await cmd_status(update, ctx)


# ───────────────────────────────────────────────
# ОБРОБКА ФОТО (після 📷)
# ───────────────────────────────────────────────

async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != OWNER_CHAT_ID:
        return
    if state_get("await_photos") != "1":
        return
    items = get_pending_images()
    if len(items) >= MAX_PHOTOS:
        await update.message.reply_text(f"Вже {MAX_PHOTOS} фото, більше не можна.")
        return
    try:
        photo = update.message.photo[-1]  # найбільша якість
        f = await photo.get_file()
        name = uuid.uuid4().hex + ".jpg"
        path = os.path.join(IMAGES_DIR, name)
        await f.download_to_drive(path)
        url = f"{PUBLIC_BASE_URL}/img/{name}"
        items.append({"url": url, "path": path})
        set_pending_images(items)
        await update.message.reply_text(f"Додав фото {len(items)}.",
                                        reply_markup=photos_keyboard())
    except Exception as e:
        logger.error(f"Помилка збереження фото: {e}")
        await update.message.reply_text("Не вдалось зберегти фото, спробуй ще раз.")


# ───────────────────────────────────────────────
# ОБРОБКА ТЕКСТУ (ручний варіант після ✍️)
# ───────────────────────────────────────────────

async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != OWNER_CHAT_ID:
        return
    if state_get("await_edit") != "1":
        return
    new_text = update.message.text.strip()
    if len(new_text) > THREADS_MAX_LEN:
        await update.message.reply_text(
            f"⚠️ Задовго ({len(new_text)}/{THREADS_MAX_LEN}). Скороти і надішли ще раз.")
        return
    state_del("await_edit")
    await publish_pending(ctx.bot, text_override=new_text)


# ───────────────────────────────────────────────
# КОМАНДИ
# ───────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != OWNER_CHAT_ID:
        await update.message.reply_text("Цей бот приватний.")
        return
    await update.message.reply_text(
        "Привіт! Я Threads-агент NEMESH.\n\n"
        "Команди:\n"
        "/post — запропонувати пост зараз (для тесту)\n"
        "/status — скільки тем лишилось\n"
        "/skip — пропустити найближчий слот (повторно: скасувати пропуск)\n"
        "/whoami — показати твій Telegram ID\n\n"
        "Внизу завжди є меню: кнопка \"Опублікувати зараз\" робить те саме, "
        "що /post, без потреби щось набирати.",
        reply_markup=MAIN_KEYBOARD)


async def cmd_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != OWNER_CHAT_ID:
        return
    await do_scheduled_post(ctx.application)


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != OWNER_CHAT_ID:
        return
    left = remaining_count()
    pending = "так" if state_get("pending_hash") else "ні"
    photos = "так" if PUBLIC_BASE_URL else "НЕ налаштовано (PUBLIC_BASE_URL)"
    await update.message.reply_text(
        f"📊 Статус:\n"
        f"• Тем у банку: {left} (з них кейсів {remaining_count('case')})\n"
        f"• Пропущено назавжди: {skipped_count()}\n"
        f"• Чекає підтвердження: {pending}\n"
        f"• Фото: {photos}\n"
        f"• Розклад: {', '.join(f'{h}:00' for h in slot_hours())} (Київ)"
        f"{f', кейси о {POST_HOUR_3}:00' if POST_HOUR_3 is not None else ''}\n"
        f"• Пропустити наступний слот: {'так' if state_get('skip_next_slot') == '1' else 'ні'}",
        reply_markup=MAIN_KEYBOARD)


async def cmd_whoami(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Твій Telegram ID: {update.effective_chat.id}")


# ───────────────────────────────────────────────
# ЗАПУСК
# ───────────────────────────────────────────────

def main():
    saved = state_get("access_token")
    if saved:
        global THREADS_ACCESS_TOKEN
        THREADS_ACCESS_TOKEN = saved

    start_img_server()

    app = Application.builder().token(TELEGRAM_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("post", cmd_post))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("whoami", cmd_whoami))
    app.add_handler(CommandHandler("skip", on_menu_skip_slot))
    app.add_handler(CallbackQueryHandler(on_button))

    # Кнопки постійного меню — ДО загального текстового хендлера,
    # інакше on_text їх перехопить першим.
    app.add_handler(MessageHandler(filters.Regex(f"^{re.escape(BTN_POST_NOW)}$"), on_menu_post_now))
    app.add_handler(MessageHandler(filters.Regex(f"^{re.escape(BTN_STATUS)}$"), on_menu_status))
    app.add_handler(MessageHandler(filters.Regex(f"^{re.escape(BTN_SKIP_SLOT)}$"), on_menu_skip_slot))

    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    jq = app.job_queue
    jq.run_daily(job_scheduled_post, time=dt_time(POST_HOUR_1, 0, tzinfo=TZ),
                 data={"hour": POST_HOUR_1, "kind": "general"})
    if POST_HOUR_3 is not None:
        jq.run_daily(job_scheduled_post, time=dt_time(POST_HOUR_3, 0, tzinfo=TZ),
                     data={"hour": POST_HOUR_3, "kind": "case"})
    jq.run_daily(job_scheduled_post, time=dt_time(POST_HOUR_2, 0, tzinfo=TZ),
                 data={"hour": POST_HOUR_2, "kind": "general"})
    jq.run_repeating(job_refresh_token, interval=30 * 24 * 3600, first=60)
    jq.run_once(job_send_menu, when=3)

    logger.info("Threads-агент (v5) запущено.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
