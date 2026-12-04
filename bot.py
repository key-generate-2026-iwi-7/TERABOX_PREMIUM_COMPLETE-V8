import asyncio
import html
import hashlib
import hmac
import json
from urllib.parse import parse_qsl
import io
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid

import aiohttp
from dotenv import load_dotenv
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter, TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

load_dotenv()  # read local .env when present; Render Environment variables also work

# ================== CONFIG ==================
BOT_NAME = "TERABOX VIDEO DOWNLOADER BOT"
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()  # initial token; later changes can be made in Admin Panel
OWNER_ID = int(os.getenv("OWNER_ID", "8546199829"))  # main admin (can add more admins from the panel)
DATA_DIR = os.getenv("DATA_DIR", "data")             # mount a Render Disk here to keep data forever
DOWNLOAD_DIR = "downloads"
PORT = int(os.getenv("PORT", "10000"))
SELF_URL = os.getenv("RENDER_EXTERNAL_URL", "")
WEBAPP_LOGO_URL = os.getenv("WEBAPP_LOGO_URL", "").strip()
MAX_PARALLEL = int(os.getenv("MAX_PARALLEL", "3"))   # simultaneous downloads
CLONE_LIMIT = int(os.getenv("CLONE_LIMIT", "3"))     # clones per normal user
WELCOME_IMG = os.path.join(DATA_DIR, "welcome.jpg")  # image chosen by admin
BANNER_IMG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "banner.jpg")  # bundled default
# ============================================

logging.basicConfig(level=logging.INFO)
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
sem = asyncio.Semaphore(MAX_PARALLEL)

# ---------------- DATABASE ----------------
DB_PATH = os.path.join(DATA_DIR, "bot.db")
_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(user_id INTEGER, bot_id INTEGER, name TEXT, username TEXT,
  joined INTEGER, banned INTEGER DEFAULT 0, PRIMARY KEY(user_id, bot_id));
CREATE TABLE IF NOT EXISTS downloads(user_id INTEGER, bot_id INTEGER, kind TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS clones(bot_id INTEGER PRIMARY KEY, token TEXT, username TEXT,
  owner_id INTEGER, status TEXT, created INTEGER);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS admins(user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS fjoin(chat_id INTEGER PRIMARY KEY, title TEXT, link TEXT);
CREATE TABLE IF NOT EXISTS cache(bot_id INTEGER, vid TEXT, kind TEXT, quality TEXT, file_id TEXT,
  PRIMARY KEY(bot_id, vid, kind, quality));
CREATE TABLE IF NOT EXISTS file_cache(token TEXT PRIMARY KEY, bot_id INTEGER, user_id INTEGER,
  file_id TEXT, filename TEXT, created INTEGER);
"""


def db_open():
    global _conn
    _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.executescript(SCHEMA)
    _conn.commit()


def q(sql, args=(), one=False, commit=False):
    with _lock:
        cur = _conn.execute(sql, args)
        if commit:
            _conn.commit()
        return (cur.fetchone() if one else cur.fetchall()) if not commit else cur


def get_set(k, default=None):
    r = q("SELECT v FROM settings WHERE k=?", (k,), one=True)
    return r["v"] if r else default


def put_set(k, v):
    q("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, v), commit=True)


db_open()


def admin_ids() -> list[int]:
    return [OWNER_ID] + [r["user_id"] for r in q("SELECT user_id FROM admins") if r["user_id"] != OWNER_ID]


def is_admin(uid: int) -> bool:
    return uid in admin_ids()


# ---------------- UI HELPERS ----------------
# Telegram's official coloured buttons: style = "primary" (blue) | "success" (green) | "danger" (red)
def B(text, cb=None, url=None, style=None):
    kw = {"text": text}
    if cb:
        kw["callback_data"] = cb
    if url:
        kw["url"] = url
    if style:
        kw["style"] = style
    return InlineKeyboardButton(**kw)


def K(text, style=None):
    return KeyboardButton(text=text, **({"style": style} if style else {}))


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
LINE = "━━━━━━━━━━━━━━━━━━"


def bar(p: float, n: int = 14) -> str:
    f = max(0, min(n, int(p / 100 * n)))
    return "▰" * f + "▱" * (n - f)


def hsize(b: float) -> str:
    if b >= 1073741824:
        return f"{b / 1073741824:.2f} GB"
    return f"{b / 1048576:.1f} MB" if b >= 1048576 else f"{b / 1024:.0f} KB"


def htime(s) -> str:
    if s is None:
        return "--:--"
    s = int(s)
    if s >= 3600:
        return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return f"{s // 60:02d}:{s % 60:02d}"


STAGES = [("fetch", "Resolve"), ("download", "Download"), ("upload", "Upload")]


def render(st: dict, i: int) -> str:
    order = [s for s, _ in STAGES]
    cur = order.index(st["stage"]) if st["stage"] in order else 0
    steps = []
    for n, (_, label) in enumerate(STAGES):
        icon = "✅" if n < cur else SPIN[i % 10] if n == cur else "▫️"
        steps.append(f"{icon} {label}")
    p = st["pct"]
    spd = f"{hsize(st['speed'])}/s" if st.get("speed") else "--"
    head = {"fetch": "CHECKING LINK", "download": "DOWNLOADING", "upload": "UPLOADING TO TELEGRAM"}[st["stage"]]
    total = hsize(st["total"]) if st["total"] else "…"
    return (
        f"⚡ <b>{head}</b>\n\n"
        f"🎞 <b>{html.escape(st['title'])[:70]}</b>\n\n"
        f"<code>{bar(p, 16)}</code>  <b>{p:.0f}%</b>\n\n"
        f"<blockquote>📦 <b>{hsize(st['done'])}</b> / {total}\n"
        f"🚀 Speed   <b>{spd}</b>\n"
        f"⏳ ETA   <b>{htime(st.get('eta'))}</b></blockquote>\n"
        + "  ›  ".join(steps)
    )


async def ui_loop(msg: Message, st: dict, markup):
    i, last = 0, ""
    while not st.get("end"):
        txt = render(st, i)
        i += 1
        if txt != last:
            try:
                await msg.edit_text(txt, reply_markup=markup)
                last = txt
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
            except Exception:
                pass
        await asyncio.sleep(1.4)


class ProgressFile(FSInputFile):
    """FSInputFile that reports upload progress and uses 1 MB chunks (faster upload)."""

    def __init__(self, path, st):
        super().__init__(path, chunk_size=2 * 1024 * 1024)
        self.st = st
        self.t0 = time.time()

    async def read(self, bot):
        async for chunk in super().read(bot):
            self.st["done"] += len(chunk)
            self.st["pct"] = min(100, self.st["done"] * 100 / max(1, self.st["total"]))
            _tick_speed(self.st, self.t0)
            yield chunk


# ---------------- TERABOX DOWNLOAD ENGINE ----------------
TERABOX_REGEX = re.compile(
    r"https?://(?:www\.)?(?:terabox\.com|1024terabox\.com|1024tera\.com|terabox\.app|teraboxlink\.com|freeterabox\.com|terabox\.ph)/[^\s]+",
    re.IGNORECASE,
)
pending: dict[str, dict] = {}
jobs: dict[str, dict] = {}
# Short-lived watch links; random tokens prevent exposing provider URLs in chat.
WATCH_LINKS: dict[str, dict] = {}
user_mode: dict[int, str] = {}
waiting: dict[int, str] = {}
bc_draft: dict[int, Message] = {}


def extract_sources(item: dict, primary: str, original: str) -> list[dict]:
    """Collect every playable quality the provider returned (best effort; formats differ)."""
    out, seen = [], set()

    def add(label, url):
        if isinstance(url, str) and url.startswith("http") and url not in seen:
            seen.add(url)
            out.append({"label": str(label)[:24], "url": url, "hls": ".m3u8" in url.lower()})

    keys = ("stream", "quality", "fast", "resolution", "format", "hls")
    for key, val in (item or {}).items():
        if not any(w in str(key).lower() for w in keys):
            continue
        if isinstance(val, dict):
            for lab, u in val.items():
                add(lab, u if isinstance(u, str) else (u.get("url") or u.get("link") or u.get("stream_url")) if isinstance(u, dict) else None)
        elif isinstance(val, list):
            for x in val:
                if isinstance(x, dict):
                    add(x.get("quality") or x.get("resolution") or x.get("label") or x.get("name") or f"Option {len(out) + 1}",
                        x.get("url") or x.get("link") or x.get("stream_url"))
                elif isinstance(x, str):
                    add(f"Option {len(out) + 1}", x)
    # primary stream first, original file always available
    srcs = []
    if primary and primary not in seen:
        srcs.append({"label": "Auto", "url": primary, "hls": ".m3u8" in primary.lower()})
        seen.add(primary)
    srcs += out
    if original and original not in seen:
        srcs.append({"label": "Original", "url": original, "hls": False})
    for n, x in enumerate(srcs):  # unique readable labels
        if sum(1 for y in srcs if y["label"] == x["label"]) > 1:
            x["label"] = f"{x['label']} {n + 1}"
    return srcs


def make_watch_button(data: dict, title: str, direct: str):
    """Mini-App 'Watch' button (our own player with quality selector). None if not playable / no public URL."""
    ext = os.path.splitext(title.lower())[1]
    mime = str(data.get("mime_type", "")).lower()
    is_video = ext in {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".mpeg", ".mpg"} or mime.startswith("video/")
    is_audio = ext in {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac"} or mime.startswith("audio/")
    primary = data.get("stream_url") or direct
    if not (primary and (is_video or is_audio) and SELF_URL):
        return None
    srcs = extract_sources(data.get("provider_item") or {}, primary, direct)
    tok = uuid.uuid4().hex
    WATCH_LINKS[tok] = {"url": srcs[0]["url"], "sources": srcs, "title": title, "created": time.time(),
                        "kind": "video" if is_video else "audio", "mime": mime}
    return InlineKeyboardButton(text="▶️ Watch", web_app=WebAppInfo(url=f"{SELF_URL.rstrip('/')}/watch/{tok}"), style="primary")


def terabox_api_token() -> str:
    return (get_set("terabox_api_token") or os.getenv("TERABOX_API_TOKEN", "")).strip()


async def resolve_terabox(url: str) -> dict:
    """Resolve a public share link using TeraBoxDevAPI.

    Provider contract: POST /api/terabox, JSON {url}, xAPI-Key header.
    Normalize its list[0] response for the rest of this bot.
    """
    token = terabox_api_token()
    if not token:
        raise RuntimeError("TeraBox API key is not configured. Ask the admin to set it in Admin Panel → TeraBox API Key.")
    timeout = aiohttp.ClientTimeout(total=60, connect=20)
    headers = {"xAPI-Key": token, "Content-Type": "application/json", "Accept": "application/json"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.post("https://teraboxdevapi.in/api/terabox", json={"url": url}) as resp:
            try:
                payload = await resp.json(content_type=None)
            except Exception:
                payload = {}
            if resp.status == 401:
                raise RuntimeError("TeraBox API key is invalid. Admin must update it in Admin Panel.")
            if resp.status == 402:
                raise RuntimeError("TeraBox API credits are exhausted. Check the provider dashboard.")
            if resp.status == 403:
                raise RuntimeError("TeraBox API access is not enabled for this account/plan.")
            if resp.status == 429:
                raise RuntimeError("TeraBox API rate limit reached. Please try again later.")
            if resp.status >= 400:
                raise RuntimeError(str(payload.get("message") or payload.get("error") or f"TeraBox API error ({resp.status})"))
            if str(payload.get("status", "")).lower() != "success":
                raise RuntimeError(str(payload.get("message") or payload.get("error") or "TeraBox API could not resolve this public link."))
            files = payload.get("list") or []
            if not files:
                raise RuntimeError("No downloadable files were found in this share link.")
            item = next((x for x in files if str(x.get("is_dir", "0")) not in ("1", "true", "True")), files[0])
            filename = item.get("name") or "TeraBox file"
            ext = os.path.splitext(filename.lower())[1]
            mime_map = {
                ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
                ".webm": "video/webm", ".mkv": "video/x-matroska", ".mp3": "audio/mpeg",
                ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg",
                ".opus": "audio/opus", ".wav": "audio/wav", ".flac": "audio/flac",
            }
            return {
                "filename": filename,
                "size_bytes": int(item.get("size") or 0),
                "mime_type": mime_map.get(ext, ""),
                "download_url": item.get("normal_dlink") or item.get("download_link") or item.get("dlink"),
                "stream_url": item.get("stream_url") or item.get("normal_dlink") or item.get("download_link"),
                "thumbnail": item.get("thumbnail"),
                "total_files": payload.get("total_files", len(files)),
                "provider_item": item,
            }


DL_CONNECTIONS = int(os.getenv("DL_CONNECTIONS", "8"))       # max parallel connections per file
DL_SEGMENT = int(os.getenv("DL_SEGMENT_MB", "4")) * 1024 * 1024  # size of each ranged piece
TG_LIMIT = int(os.getenv("TG_UPLOAD_LIMIT_MB", "50")) * 1024 * 1024  # Bot API upload limit (raise only with a local Bot API server)


def _tick_speed(st: dict, t0: float):
    el = max(0.001, time.time() - t0)
    st["speed"] = st["done"] / el
    if st["speed"] > 0 and st.get("total"):
        st["eta"] = max(0, (st["total"] - st["done"]) / st["speed"])


async def _single_download(session, url: str, dest: str, st: dict) -> int:
    async with session.get(url, allow_redirects=True) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"TeraBox file server returned HTTP {resp.status}.")
        total = int(resp.headers.get("Content-Length") or 0)
        st.update(stage="download", total=total, done=0, pct=0.0)
        written, t0 = 0, time.time()
        with open(dest, "wb") as out:
            async for chunk in resp.content.iter_chunked(1024 * 1024):
                written += len(chunk)
                out.write(chunk)
                st["done"] = written
                st["total"] = total or written
                st["pct"] = min(99, written * 100 / max(1, st["total"]))
                _tick_speed(st, t0)
        return written


async def _parallel_download(session, url: str, total: int, dest: str, st: dict, conns: int) -> int:
    st.update(stage="download", total=total, done=0, pct=0.0, speed=None, eta=None)
    t0 = time.time()
    loop = asyncio.get_running_loop()
    with open(dest, "wb") as f:
        f.truncate(total)
    fd = os.open(dest, os.O_RDWR)
    queue: asyncio.Queue = asyncio.Queue()
    for start in range(0, total, DL_SEGMENT):
        queue.put_nowait((start, min(start + DL_SEGMENT, total) - 1))

    async def fetch_segment(a: int, b: int):
        last = None
        for attempt in range(3):
            counted = 0
            try:
                async with session.get(url, headers={"Range": f"bytes={a}-{b}"}) as resp:
                    if resp.status != 206:
                        raise RuntimeError(f"server ignored range (HTTP {resp.status})")
                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(512 * 1024):
                        buf += chunk
                        counted += len(chunk)
                        st["done"] += len(chunk)
                        st["pct"] = min(99, st["done"] * 100 / total)
                        _tick_speed(st, t0)
                    if len(buf) != b - a + 1:
                        raise RuntimeError("short segment")
                await loop.run_in_executor(None, os.pwrite, fd, bytes(buf), a)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                last = e
                st["done"] -= counted
                await asyncio.sleep(0.5 + attempt)
        raise RuntimeError(f"segment failed: {last}")

    async def worker():
        while True:
            try:
                a, b = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            await fetch_segment(a, b)

    workers = [asyncio.create_task(worker()) for _ in range(max(1, min(conns, queue.qsize())))]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    finally:
        os.close(fd)
    st["done"] = total
    return total


async def download_terabox_file(url: str, dest: str, st: dict) -> int:
    """Fast download. Tries many parallel connections, automatically falls back to fewer
    connections and finally to one plain stream, so the file always gets downloaded if possible."""
    timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=60)
    conn = aiohttp.TCPConnector(limit=0, ttl_dns_cache=300, enable_cleanup_closed=True)
    async with aiohttp.ClientSession(timeout=timeout, connector=conn) as session:
        total, ranged, final_url = 0, False, url
        try:
            async with session.get(url, headers={"Range": "bytes=0-0"}, allow_redirects=True) as r:
                final_url = str(r.url)
                if r.status == 206:
                    cr = r.headers.get("Content-Range", "")
                    if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                        total, ranged = int(cr.rsplit("/", 1)[1]), True
                elif r.status >= 400:
                    raise RuntimeError(f"TeraBox file server returned HTTP {r.status}.")
        except RuntimeError:
            raise
        except Exception as e:
            logging.warning(f"range probe failed, using single stream: {e}")

        if ranged and total >= 2 * DL_SEGMENT:
            for conns in dict.fromkeys([DL_CONNECTIONS, 3]):
                if conns <= 1:
                    continue
                try:
                    return await _parallel_download(session, final_url, total, dest, st, conns)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logging.warning(f"parallel download ({conns} connections) failed: {e}")
        # last resort: one plain connection (always the most compatible)
        st.update(done=0, pct=0.0, speed=None, eta=None)
        return await _single_download(session, final_url, dest, st)


# ---------------- TEXTS / KEYBOARDS ----------------
BTN_VIDEO, BTN_CLONE, BTN_CONTACT, BTN_HELP, BTN_ADMIN = (
    "📥 Download", "🤖 Clone Bots", "💬 Contact Admin", "❓ Help", "🛡 Admin Panel")
MENU_BTNS = {BTN_VIDEO, BTN_CLONE, BTN_CONTACT, BTN_HELP, BTN_ADMIN}

START_TEXT = (
    "📥 <b>SEND ME ANY TERABOX LINK</b>\n\n"
    "<blockquote>"
    "1️⃣ Send a public TeraBox share link.\n"
    "2️⃣ I fetch the file at turbo speed.\n"
    "3️⃣ Get the video right here in Telegram."
    "</blockquote>\n"
    "💡 Paste your link below and I'll do the rest."
)
CLONE_EXTRA = (
    "\n\n🤖 <b>Want your own free bot like this?</b>\n"
    "<blockquote>Tap <b>Clone Bots</b> below. It opens our <b>main bot</b>, "
    "where you send your BotFather token and get your own copy that you can "
    "start, stop or remove anytime.</blockquote>"
)
HELP_TEXT = (
    "❓ <b>Help</b>\n\n<blockquote>"
    "• Send a public TeraBox share link.\n"
    "• Private, expired, or deleted links cannot be processed.\n"
    "• The bot attempts to upload the full file. Telegram or the hosting/API provider may still enforce their own limits; if upload is rejected, a direct link is offered when available."
    "</blockquote>\n💬 Need help? Use /contact_admin"
)
COMMANDS = [
    BotCommand(command="start", description="🏠 Start the bot"),
    BotCommand(command="download", description="📥 Download a TeraBox file"),
    BotCommand(command="clone", description="🤖 Create your own bot"),
    BotCommand(command="contact_admin", description="💬 Contact admin"),
    BotCommand(command="help", description="❓ Help"),
]
MAIN_USERNAME = ""


def main_kb(uid: int, is_clone: bool = False) -> ReplyKeyboardMarkup:
    if is_clone:  # clone bots: NO Clone Bots button in the bottom keyboard
        rows = [[K(BTN_VIDEO, "primary")],
                [K(BTN_CONTACT, "success"), K(BTN_HELP, "primary")]]
    else:
        rows = [[K(BTN_VIDEO, "primary")],
                [K(BTN_CLONE, "primary"), K(BTN_CONTACT, "success")],
                [K(BTN_HELP, "primary")]]
    if is_admin(uid) and not is_clone:
        rows.append([K(BTN_ADMIN, "danger")])  # extra button only for admins
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, input_field_placeholder="Paste a TeraBox share link...")


_name_cache: dict[int, tuple[str, str]] = {}


ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "animefreeking").strip().lstrip("@")  # optional: owner's public @username


async def admin_url(bot: Bot) -> str:
    """Best link that opens the owner's chat. Prefers a public @username (always works),
    resolved through the MAIN bot first (the owner has surely started it; clones may not know him)."""
    a = OWNER_ID
    if ADMIN_USERNAME:
        return f"https://t.me/{ADMIN_USERNAME}"
    if a in _name_cache and _name_cache[a][1].startswith("https://"):
        return _name_cache[a][1]
    for b in [x for x in (MAIN_BOT, bot) if x is not None]:
        try:
            c = await b.get_chat(a)
            if c.username:
                _name_cache[a] = (c.full_name or "Admin", f"https://t.me/{c.username}")
                return _name_cache[a][1]
        except Exception:
            continue
    return f"tg://user?id={a}"  # last resort (not cached, so a username is picked up later)


async def admin_buttons(bot: Bot) -> list:
    """Button that opens the owner's chat."""
    return [[B("💬 ADMIN", url=await admin_url(bot), style="success")]]



# ---------------- CLONE MANAGER ----------------
clones: dict[int, dict] = {}  # bot_id -> {bot, dp, task}
TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{30,}$")


def new_bot(token: str) -> Bot:
    return Bot(token, session=AiohttpSession(timeout=900), default=DefaultBotProperties(parse_mode=ParseMode.HTML))


async def start_clone(bid: int):
    if bid in clones:
        return
    row = q("SELECT * FROM clones WHERE bot_id=?", (bid,), one=True)
    if not row:
        return
    cb = new_bot(row["token"])
    dp = build_dispatcher(is_clone=True)
    await cb.delete_webhook(drop_pending_updates=True)
    try:
        await cb.set_my_commands(COMMANDS)
        await cb.set_my_description("🤖 Download TeraBox videos in Telegram\n⚡ Turbo speed\n🌍 Make your own free bot\n\nTap Start ⚡")
        await cb.set_my_short_description("📥 TeraBox video downloader • Make your own free bot")
    except Exception:
        pass

    async def runner():
        try:
            await dp.start_polling(cb, handle_signals=False, close_bot_session=True)
        except asyncio.CancelledError:
            pass
        except TelegramUnauthorizedError:
            q("UPDATE clones SET status='invalid' WHERE bot_id=?", (bid,), commit=True)
        except Exception as e:
            logging.exception(e)
        finally:
            clones.pop(bid, None)

    clones[bid] = {"bot": cb, "dp": dp, "task": asyncio.create_task(runner())}
    q("UPDATE clones SET status='running' WHERE bot_id=?", (bid,), commit=True)


async def stop_clone(bid: int, status="stopped"):
    c = clones.pop(bid, None)
    if c:
        c["task"].cancel()
        await asyncio.gather(c["task"], return_exceptions=True)
        try:
            await c["bot"].session.close()
        except Exception:
            pass
    q("UPDATE clones SET status=? WHERE bot_id=?", (status, bid), commit=True)


def clone_list_view(uid: int, all_clones=False):
    rows = q("SELECT * FROM clones ORDER BY created") if all_clones else \
        q("SELECT * FROM clones WHERE owner_id=? ORDER BY created", (uid,))
    text = "🤖 <b>CLONE BOTS</b>\n\n<blockquote>Your own free copy of this bot.\nStart, stop or remove it anytime.</blockquote>\n\n"
    keys = []
    if not rows:
        text += "You have no clone bots yet."
    for r in rows:
        run = r["bot_id"] in clones
        owner = f" (owner {r['owner_id']})" if all_clones else ""
        text += f"{'🟢' if run else '🔴'} @{r['username']} — <i>{'running' if run else r['status']}</i>{owner}\n"
        keys.append([
            B(f"⏹ Stop @{r['username']}", f"cl:stop:{r['bot_id']}", style="danger") if run
            else B(f"▶️ Start @{r['username']}", f"cl:start:{r['bot_id']}", style="success"),
            B("🗑 Remove", f"cl:rm:{r['bot_id']}", style="danger"),
        ])
    keys.append([B("➕ Add Clone Bot", "cl:add", style="success")])
    return text, InlineKeyboardMarkup(inline_keyboard=keys)


async def setup_animation(msg: Message, steps: list[str]):
    for n, s in enumerate(steps, 1):
        p = n * 100 / len(steps)
        try:
            await msg.edit_text(f"⚡ <b>CREATING YOUR BOT</b>\n{LINE}\n<code>{bar(p)}</code> <b>{p:.0f}%</b>\n\n"
                                + "\n".join(f"{'✅' if i < n else '▫️'} {t}" for i, t in enumerate(steps, 1)))
        except Exception:
            pass
        await asyncio.sleep(0.5)


# ---------------- FORCE JOIN ----------------
MAIN_BOT: Bot | None = None
_fj_ok: dict[int, float] = {}
FJ_TEXT = ("🔐 <b>JOIN REQUIRED</b>\n\n<blockquote>To use this bot, please join our channel(s) below, "
           "then tap <b>✅ I've Joined</b>.</blockquote>")



# ---------------- EDITABLE SCREENS (text + image, all editable from the Admin Panel) ----------------
CONTACT_TEXT = "💬 <b>CONTACT ADMIN</b>\n\n<blockquote>Tap a button below — the admin's chat opens.</blockquote>"
DOWNLOAD_TEXT = "📥 Send a public TeraBox share link 🔗"
MAINT_TEXT = "🔧 <b>Maintenance</b>\nWe'll be back shortly."
# key: (label, default text, settings key that stores the custom text)
SCREENS = {
    "welcome": ("🏠 Welcome", START_TEXT, "welcome"),
    "help": ("❓ Help", HELP_TEXT, "text:help"),
    "contact": ("💬 Contact Admin", CONTACT_TEXT, "text:contact"),
    "download": ("📥 Download prompt", DOWNLOAD_TEXT, "text:download"),
    "fjoin": ("🔐 Join Required", FJ_TEXT, "fj_text"),
    "maint": ("🔧 Maintenance", MAINT_TEXT, "text:maint"),
}
LOGO_IMG = os.path.join(DATA_DIR, "player_logo.img")  # logo of the Mini-App player / splash


def screen_text(name: str) -> str:
    _, default, key = SCREENS[name]
    return get_set(key, default)


def screen_img_path(name: str) -> str:
    return WELCOME_IMG if name == "welcome" else os.path.join(DATA_DIR, f"img_{name}.jpg")


def screen_img(name: str):
    """Custom image if the admin set one (welcome falls back to the bundled banner)."""
    cands = [screen_img_path(name)] + ([BANNER_IMG] if name == "welcome" else [])
    return next((x for x in cands if os.path.exists(x)), None)


async def send_screen(target, name: str, markup=None, text: str | None = None):
    """Send a screen as image+caption. Long text (>1024) is sent as photo + separate message,
    and any photo problem falls back to plain text, so the user always gets a reply."""
    text = screen_text(name) if text is None else text
    img = screen_img(name)
    if img:
        try:
            if len(text) <= 1000:
                return await target.answer_photo(FSInputFile(img), caption=text, reply_markup=markup)
            await target.answer_photo(FSInputFile(img))
            return await target.answer(text, reply_markup=markup)
        except Exception as e:
            logging.warning(f"screen '{name}' image failed ({e}); sending text only")
    return await target.answer(text, reply_markup=markup)


async def answer_with_admin(m: Message, name: str):
    """Screen + admin button; if Telegram rejects the button, resend with a plain link."""
    try:
        return await send_screen(m, name, InlineKeyboardMarkup(inline_keyboard=await admin_buttons(m.bot)))
    except Exception as e:
        logging.warning(f"admin button rejected, sending plain: {e}")
        return await send_screen(m, name, text=screen_text(name) + f'\n\n👤 <a href="tg://user?id={OWNER_ID}">Contact Admin</a>')


async def save_image(bot: Bot, m: Message, dest: str) -> bool:
    """Save a photo OR an image sent as a file."""
    if m.photo:
        await bot.download(m.photo[-1], destination=dest)
        return True
    if m.document and (m.document.mime_type or "").startswith("image/"):
        await bot.download(m.document, destination=dest)
        return True
    return False


async def fj_missing(uid: int, bot_id: int | None = None, force: bool = False) -> list:
    """Channels the user has NOT joined yet (empty list = allowed). Always checked with the main bot."""
    if MAIN_BOT is None or get_set("fj_on") != "1" or is_admin(uid):
        return []
    if bot_id not in (None, MAIN_BOT.id) and get_set("fj_clone", "1") != "1":
        return []
    if not force and time.time() - _fj_ok.get(uid, 0) < 120:
        return []
    missing = []
    for r in q("SELECT * FROM fjoin ORDER BY rowid"):
        try:
            mem = await MAIN_BOT.get_chat_member(r["chat_id"], uid)
            if mem.status in ("left", "kicked") or getattr(mem, "is_member", True) is False:
                missing.append(r)
        except Exception as e:  # bot not admin / channel gone -> never lock users out
            logging.warning(f"force-join check failed for {r['chat_id']}: {e}")
    if not missing:
        _fj_ok[uid] = time.time()
    return missing


async def fj_prompt(event, missing):
    rows = [[B(f"📢 {r['title'][:30]}", url=r["link"], style="primary")] for r in missing if r["link"]]
    rows.append([B("✅ I've Joined", "fjc", style="success")])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    if isinstance(event, CallbackQuery):
        await event.answer("🔐 Please join first", show_alert=True)
        return await send_screen(event.message, "fjoin", markup)
    await send_screen(event, "fjoin", markup)


def fj_view():
    on = get_set("fj_on") == "1"
    on_clone = get_set("fj_clone", "1") == "1"
    rows = q("SELECT * FROM fjoin ORDER BY rowid")
    text = ("🔐 <b>FORCE JOIN</b>\n\n<blockquote>Users must join these channels / groups before using the bot. "
            "Everything is controlled from here.</blockquote>\n\n"
            f"Force Join: <b>{'🟢 ON' if on else '🔴 OFF'}</b>\n"
            f"Clone bots: <b>{'🟢 ON' if on_clone else '🔴 OFF'}</b>\n\n")
    text += "\n".join(f"{n}. {html.escape(r['title'])}" for n, r in enumerate(rows, 1)) if rows else "No channels added yet."
    keys = [
        [B("🟢 Force Join: ON" if on else "🔴 Force Join: OFF", "fja:toggle", style="success" if on else "danger")],
        [B("🤖 Clone bots: ON" if on_clone else "🤖 Clone bots: OFF", "fja:clone", style="success" if on_clone else "danger")],
        [B("➕ Add Channel / Group", "fja:add", style="success")],
    ]
    for r in rows:
        keys.append([B(f"🗑 Remove {r['title'][:28]}", f"fja:rm:{r['chat_id']}", style="danger")])
    keys.append([B("✏️ Join Message", "fja:text", style="primary"), B("♻️ Reset Message", "fja:treset", style="danger")])
    return text, InlineKeyboardMarkup(inline_keyboard=keys)


# ---------------- MIDDLEWARE ----------------
class Guard(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        if u:
            bid = event.bot.id
            q("INSERT OR IGNORE INTO users VALUES(?,?,?,?,?,0)", (u.id, bid, u.full_name, u.username, int(time.time())), commit=True)
            r = q("SELECT banned FROM users WHERE user_id=? AND bot_id=?", (u.id, bid), one=True)
            if r and r["banned"] and not is_admin(u.id):
                return
            if get_set("maint") == "1" and not is_admin(u.id):
                if isinstance(event, CallbackQuery):
                    return await event.answer("🔧 Maintenance - try later", show_alert=True)
                return await send_screen(event, "maint")
            if not (isinstance(event, CallbackQuery) and event.data == "fjc"):
                missing = await fj_missing(u.id, event.bot.id)
                if missing:
                    return await fj_prompt(event, missing)
        return await handler(event, data)




kb_msg: dict[tuple, int] = {}


async def put_keyboard(bot: Bot, chat_id: int, uid: int, is_clone: bool = False):
    """Send the small PERMANENT message that carries the bottom menu keyboard.
    (Telegram hides the keyboard if its carrier message is deleted, so this one is never
    deleted - only replaced by the next one.) The emoji placeholder carries NO keyboard,
    so deleting the emoji can never remove the keyboard."""
    msg = await bot.send_message(chat_id, "<b>Paste your TeraBox link below</b>",
                                 reply_markup=main_kb(uid, is_clone))
    kb_msg[(bot.id, chat_id)] = msg.message_id  # nothing is auto-deleted any more


class Instant(BaseMiddleware):
    """No emoji placeholder any more. Only after /start (non-admin) it sends the small
    permanent message that carries the bottom keyboard."""

    def __init__(self, is_clone: bool = False):
        self.is_clone = is_clone

    async def __call__(self, handler, event: Message, data):
        result = await handler(event, data)
        t = (event.text or "").strip()
        if event.from_user and t.split("@")[0].lower().startswith("/start") and not is_admin(event.from_user.id):
            try:
                await put_keyboard(event.bot, event.chat.id, event.from_user.id, self.is_clone)
            except Exception:
                logging.exception("keyboard message failed")
        return result


# ---------------- HANDLERS ----------------
def build_router(is_clone: bool) -> Router:
    r = Router()
    r.message.outer_middleware(Guard())
    r.callback_query.outer_middleware(Guard())
    r.message.outer_middleware(Instant(is_clone))

    async def send_welcome(m: Message, uid: int):
        if is_admin(uid):
            # admins: only the welcome message - menu keyboard is attached to it
            return await send_screen(m, "welcome", main_kb(uid, is_clone))
        # normal users: welcome + Clone Bots button directly under it
        text = screen_text("welcome")
        rows = []
        if is_clone:
            text += get_set("clone_extra", CLONE_EXTRA)
            rows.append([B("🤖 Clone Bots", url=f"https://t.me/{MAIN_USERNAME}", style="primary")])
        else:
            rows.append([B("🤖 Clone Bots", "cl:list", style="primary")])
        try:
            rows += await admin_buttons(m.bot)
        except Exception:
            pass
        await send_screen(m, "welcome", InlineKeyboardMarkup(inline_keyboard=rows), text=text)

    # ---- basic ----
    @r.message(CommandStart())
    async def start(m: Message):
        user_mode.pop(m.from_user.id, None)
        waiting.pop(m.from_user.id, None)
        try:
            await send_welcome(m, m.from_user.id)
        except Exception:
            logging.exception("send_welcome failed")
            try:  # last-resort plain welcome so the user always gets a reply
                await m.answer(START_TEXT, reply_markup=main_kb(m.from_user.id, is_clone))
            except Exception:
                logging.exception("fallback welcome failed")

    @r.message(Command("download"))
    @r.message(F.text == BTN_VIDEO)
    async def mode_download(m: Message):
        await send_screen(m, "download")

    @r.message(Command("help"))
    @r.message(F.text == BTN_HELP)
    async def help_cmd(m: Message):
        await answer_with_admin(m, "help")

    @r.message(Command("contact_admin"))
    @r.message(F.text == BTN_CONTACT)
    async def contact(m: Message):
        await answer_with_admin(m, "contact")

    @r.callback_query(F.data == "fjc")
    async def fj_check(cb: CallbackQuery):
        if await fj_missing(cb.from_user.id, cb.bot.id, force=True):
            return await cb.answer("❌ Please join all channels first", show_alert=True)
        await cb.answer("✅ Verified!")
        try:
            await cb.message.delete()
        except Exception:
            pass
        await send_welcome(cb.message, cb.from_user.id)
        if not is_admin(cb.from_user.id):
            await put_keyboard(cb.bot, cb.message.chat.id, cb.from_user.id, is_clone)

    # ---- clone entry (main bot only; clone shows a link to main bot) ----
    @r.message(Command("clone"))
    @r.message(F.text == BTN_CLONE)
    async def clone_cmd(m: Message):
        if is_clone:
            return await m.answer("🤖 Create your own bot from our main bot 👇",
                                  reply_markup=kb([B("🤖 Clone Bots", url=f"https://t.me/{MAIN_USERNAME}", style="primary")]))
        t, k = clone_list_view(m.from_user.id)
        await m.answer(t, reply_markup=k)

    if not is_clone:
        @r.callback_query(F.data == "cl:list")
        async def cl_list(cb: CallbackQuery):
            await cb.answer()
            t, k = clone_list_view(cb.from_user.id)
            await cb.message.answer(t, reply_markup=k)

        @r.callback_query(F.data == "cl:add")
        async def cl_add(cb: CallbackQuery):
            n = q("SELECT COUNT(*) c FROM clones WHERE owner_id=?", (cb.from_user.id,), one=True)["c"]
            if n >= CLONE_LIMIT and not is_admin(cb.from_user.id):
                return await cb.answer(f"Limit reached ({CLONE_LIMIT} bots)", show_alert=True)
            await cb.answer()
            waiting[cb.from_user.id] = "token"
            await cb.message.answer(
                "🔑 <b>SEND YOUR BOT TOKEN</b>\n\n<blockquote>1. Open @BotFather\n2. Send /newbot and create a bot\n"
                "3. Copy the <b>token</b> and send it here</blockquote>\nSend /start to cancel.")

        @r.callback_query(F.data.regexp(r"^cl:(start|stop|rm):\d+$"))
        async def cl_act(cb: CallbackQuery):
            _, act, bid = cb.data.split(":")
            bid = int(bid)
            row = q("SELECT * FROM clones WHERE bot_id=?", (bid,), one=True)
            if not row or (row["owner_id"] != cb.from_user.id and not is_admin(cb.from_user.id)):
                return await cb.answer("Not found", show_alert=True)
            if act == "start":
                await start_clone(bid)
                await cb.answer("▶️ Started")
            elif act == "stop":
                await stop_clone(bid)
                await cb.answer("⏹ Stopped")
            else:
                await stop_clone(bid)
                q("DELETE FROM clones WHERE bot_id=?", (bid,), commit=True)
                await cb.answer("🗑 Removed")
            t, k = clone_list_view(cb.from_user.id, all_clones=is_admin(cb.from_user.id) and row["owner_id"] != cb.from_user.id)
            await cb.message.edit_text(t, reply_markup=k)

        def wait_for(*kinds):
            def f(m: Message) -> bool:
                if waiting.get(m.from_user.id) not in kinds:
                    return False
                return not (m.text and (m.text.startswith("/") or m.text in MENU_BTNS))
            return f

        @r.message(F.text, wait_for("token"))
        async def got_token(m: Message):
            waiting.pop(m.from_user.id, None)
            token = m.text.strip()
            try:
                await m.delete()  # hide token from chat
            except Exception:
                pass
            if not TOKEN_RE.match(token):
                return await m.answer("❌ That doesn't look like a bot token. Tap Clone Bots → Add again.")
            msg = await m.answer("🔎 Checking token...")
            tb = new_bot(token)
            try:
                me = await tb.get_me()
            except Exception:
                await tb.session.close()
                return await msg.edit_text("❌ Invalid token. Copy it again from @BotFather.")
            await tb.session.close()
            if me.id == m.bot.id or q("SELECT 1 FROM clones WHERE bot_id=?", (me.id,), one=True):
                return await msg.edit_text("⚠️ This bot is already added.")
            q("INSERT INTO clones VALUES(?,?,?,?,?,?)", (me.id, token, me.username, m.from_user.id, "stopped", int(time.time())), commit=True)
            await setup_animation(msg, ["Token verified", "Copying script", "Applying welcome message", "Launching bot"])
            await start_clone(me.id)
            await msg.edit_text(f"✅ <b>YOUR BOT IS LIVE!</b>\n\n🤖 @{me.username}\n\n"
                                "Manage it anytime from <b>🤖 Clone Bots</b> (start / stop / remove).",
                                reply_markup=kb([B(f"🚀 Open @{me.username}", url=f"https://t.me/{me.username}", style="success")],
                                                [B("🤖 My Clone Bots", "cl:list", style="primary")]))

    # ---- admin panel (main bot only) ----
    if not is_clone:
        def panel_kb():
            maint = get_set("maint") == "1"
            return kb(
                [B("📊 Stats", "ad:stats", style="primary"), B("👥 Users", "ad:users", style="primary")],
                [B("📢 Broadcast", "ad:bc", style="success"), B("🤖 All Clones", "ad:clones", style="success")],
                [B("🖼 Welcome Image", "ad:img", style="primary"), B("✏️ Welcome Text", "ad:wtext", style="primary")],
                [B("📝 Clone Extra Text", "ad:xtext", style="primary"), B("♻️ Reset Welcome", "ad:reset", style="danger")],
                [B("🎨 Screens & Images", "sc:menu", style="success"), B("🎬 Player Logo", "sc:logo", style="primary")],
                [B("🔐 Force Join", "fja:menu", style="success")],
                [B("🚫 Ban", "ad:ban", style="danger"), B("✅ Unban", "ad:unban", style="success")],
                [B("➕ Add Admin", "ad:addadm", style="success"), B("➖ Remove Admin", "ad:rmadm", style="danger")],
                [B("🔑 Main Bot Token", "ad:main_token", style="primary")],
                [B("🔐 TeraBox API Key", "ad:terabox_token", style="success"), B("🧪 Test API", "ad:terabox_test", style="primary")],
                [B("💾 Backup DB", "ad:backup", style="primary")],
                [B("📥 Restore DB", "ad:restore", style="danger")],
                [B("🟢 Maintenance: OFF" if not maint else "🔴 Maintenance: ON", "ad:maint", style="danger" if maint else "success")],
            )

        def admin_only(x) -> bool:
            return is_admin(x.from_user.id)

        @r.message(F.text == BTN_ADMIN, admin_only)
        @r.message(Command("admin"), admin_only)
        async def admin_open(m: Message):
            await m.answer("🛡 <b>ADMIN PANEL</b>\n\n<blockquote>Full control of your bot.</blockquote>", reply_markup=panel_kb())

        PROMPTS = {
            "bc": ("📢 Send the message to broadcast (text / photo / video / any).", "bc"),
            "img": ("🖼 Send the new <b>welcome image</b> as a photo.", "img"),
            "wtext": ("✏️ Send the new <b>welcome text</b> (HTML allowed).", "wtext"),
            "xtext": ("📝 Send the <b>extra text</b> shown under the welcome message in clone bots (HTML allowed).", "xtext"),
            "ban": ("🚫 Send the <b>user id</b> to ban.", "ban"),
            "unban": ("✅ Send the <b>user id</b> to unban.", "unban"),
            "addadm": ("➕ Send the <b>user id</b> of the new admin.", "addadm"),
            "rmadm": ("➖ Send the <b>user id</b> of the admin to remove.", "rmadm"),
            "main_token": ("🔑 Send the new <b>Main Bot Token</b> from BotFather. The token will be validated and saved securely. Render restart is required to activate it.", "main_token"),
            "terabox_token": ("🔐 Send your <b>TeraBoxDevAPI Key</b> (starts with tbx_). It will be stored in the bot database and used by the main bot and clone bots. Do not share it publicly.", "terabox_token"),
            "terabox_test": ("🧪 Send one public TeraBox share link to test the API key. This checks link resolution only; it will not download the file.", "terabox_test"),
            "restore": ("📥 Send the <b>bot.db</b> backup file.", "restore"),
        }

        @r.callback_query(F.data.startswith("ad:"), admin_only)
        async def admin_cb(cb: CallbackQuery):
            act = cb.data[3:]
            uid = cb.from_user.id
            await cb.answer()
            if act in PROMPTS:
                if act in ("addadm", "rmadm") and uid != OWNER_ID:
                    return await cb.message.answer("⛔ Only the owner can do this.")
                waiting[uid] = PROMPTS[act][1]
                return await cb.message.answer(PROMPTS[act][0] + "\n<i>Send /start to cancel.</i>")
            if act == "stats":
                day = int(time.time()) - 86400
                s = lambda sql, a=(): q(sql, a, one=True)[0]
                await cb.message.answer(
                    "📊 <b>STATS</b>\n\n<blockquote>"
                    f"👥 Users (all bots): <b>{s('SELECT COUNT(*) FROM users')}</b>\n"
                    f"🆕 New (24h): <b>{s('SELECT COUNT(*) FROM users WHERE joined>?', (day,))}</b>\n"
                    f"🚫 Banned: <b>{s('SELECT COUNT(*) FROM users WHERE banned=1')}</b>\n"
                    f"📥 TeraBox downloads: <b>{s('SELECT COUNT(*) FROM downloads')}</b> (24h: {s('SELECT COUNT(*) FROM downloads WHERE ts>?', (day,))})\n"
                    f"🤖 Clones: <b>{len(clones)}</b> running / {s('SELECT COUNT(*) FROM clones')} total\n"
                    f"🛡 Admins: <b>{len(admin_ids())}</b>"
                    "</blockquote>")
            elif act == "users":
                rows = q("SELECT * FROM users ORDER BY joined DESC")
                txt = "\n".join(f"{x['user_id']}\t{x['bot_id']}\t{x['name']}\t@{x['username'] or '-'}\t{'BANNED' if x['banned'] else ''}" for x in rows)
                await cb.message.answer_document(BufferedInputFile(txt.encode(), "users.txt"), caption=f"👥 {len(rows)} users")
            elif act == "clones":
                t, k = clone_list_view(uid, all_clones=True)
                await cb.message.answer(t, reply_markup=k)
            elif act == "reset":
                if os.path.exists(WELCOME_IMG):
                    os.remove(WELCOME_IMG)
                q("DELETE FROM settings WHERE k IN ('welcome','clone_extra')", commit=True)
                await cb.message.answer("♻️ Welcome message reset to default.")
            elif act == "maint":
                put_set("maint", "0" if get_set("maint") == "1" else "1")
                await cb.message.edit_reply_markup(reply_markup=panel_kb())
            elif act == "backup":
                with _lock:
                    _conn.commit()
                await cb.message.answer_document(FSInputFile(DB_PATH, filename="bot.db"), caption="💾 Keep this safe - it holds clone tokens and settings!")

        @r.callback_query(F.data.in_({"bcgo", "bcno"}), admin_only)
        async def bc_confirm(cb: CallbackQuery):
            draft = bc_draft.pop(cb.from_user.id, None)
            await cb.answer()
            if cb.data == "bcno" or not draft:
                return await cb.message.edit_text("❌ Broadcast cancelled.")
            users = [x["user_id"] for x in q("SELECT user_id FROM users WHERE bot_id=? AND banned=0", (cb.bot.id,))]
            ok = fail = 0
            for n, u in enumerate(users, 1):
                try:
                    await cb.bot.copy_message(u, draft.chat.id, draft.message_id)
                    ok += 1
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after)
                except Exception:
                    fail += 1
                if n % 20 == 0:
                    p = n * 100 / len(users)
                    try:
                        await cb.message.edit_text(f"📢 <b>SENDING</b>\n<code>{bar(p)}</code> {p:.0f}%\n✅ {ok}  ❌ {fail}")
                    except Exception:
                        pass
                await asyncio.sleep(0.04)
            await cb.message.edit_text(f"📢 <b>DONE</b>\n✅ Sent: {ok}\n❌ Failed: {fail}")

        @r.message(F.text, wait_for("wtext", "xtext", "fj_text", "ban", "unban", "addadm", "rmadm", "bc", "main_token", "terabox_token"), admin_only)
        async def admin_text(m: Message):
            what = waiting.pop(m.from_user.id)
            t = m.text
            if what == "wtext":
                put_set("welcome", t)
                return await m.answer("✅ Welcome text updated.")
            if what == "xtext":
                put_set("clone_extra", "\n\n" + t)
                return await m.answer("✅ Clone extra text updated.")
            if what == "fj_text":
                put_set("fj_text", t)
                return await m.answer("✅ Join message updated.")
            if what == "terabox_token":
                api_token = t.strip()
                if len(api_token) < 12 or "\n" in api_token or " " in api_token:
                    return await m.answer("❌ API key format looks invalid. Copy the complete key from your TeraBoxDevAPI dashboard.")
                put_set("terabox_api_token", api_token)
                try:
                    await m.delete()
                except Exception:
                    pass
                return await m.answer("✅ TeraBoxDevAPI key saved securely in the bot database. Main Bot and Clone Bots will use it immediately; no restart is needed.")
            if what == "main_token":
                token = t.strip()
                if not TOKEN_RE.fullmatch(token):
                    return await m.answer("❌ Token format is invalid. Send the complete BotFather token.")
                test_bot = None
                try:
                    test_bot = new_bot(token)
                    me = await test_bot.get_me()
                    if q("SELECT 1 FROM clones WHERE bot_id=?", (me.id,), one=True):
                        return await m.answer("❌ This token is already registered as a clone bot. Use a different Main Bot token.")
                    if me.id == m.bot.id:
                        return await m.answer("ℹ️ This is already the active Main Bot token.")
                    put_set("main_bot_token", token)
                except Exception:
                    return await m.answer("❌ Telegram rejected this token. Check it in BotFather and try again.")
                finally:
                    if test_bot:
                        await test_bot.session.close()
                return await m.answer("✅ Main Bot Token validated and saved.\n\n♻️ Restart the Render service once to activate the new token. The current bot will keep running until restart.")
            if what == "bc":
                bc_draft[m.from_user.id] = m
            else:
                if not t.strip().lstrip("-").isdigit():
                    return await m.answer("❌ Send a numeric user id.")
                uid = int(t.strip())
                if what in ("ban", "unban"):
                    q("UPDATE users SET banned=? WHERE user_id=?", (1 if what == "ban" else 0, uid), commit=True)
                    return await m.answer(f"{'🚫 Banned' if what == 'ban' else '✅ Unbanned'} {uid}")
                if what == "addadm":
                    q("INSERT OR IGNORE INTO admins VALUES(?)", (uid,), commit=True)
                    return await m.answer(f"✅ {uid} is now an admin.")
                q("DELETE FROM admins WHERE user_id=?", (uid,), commit=True)
                _name_cache.pop(uid, None)
                return await m.answer(f"➖ {uid} removed from admins.")
            await m.answer("👆 Send this to all users?", reply_markup=kb(
                [B("✅ Send now", "bcgo", style="success"), B("❌ Cancel", "bcno", style="danger")]))

        @r.message(F.photo | F.document, wait_for("img"), admin_only)
        async def admin_photo(m: Message):
            if not await save_image(m.bot, m, WELCOME_IMG):
                return await m.answer("❌ That is not an image. Send a photo or an image file.")
            waiting.pop(m.from_user.id, None)
            await m.answer("✅ Welcome image updated (also used in all clone bots).")

        @r.message(F.document, wait_for("restore"), admin_only)
        async def admin_doc(m: Message):
            waiting.pop(m.from_user.id, None)
            name = (m.document.file_name or "").lower()
            if not name.endswith(".db"):
                return await m.answer("Send the <b>bot.db</b> file")
            tmp = DB_PATH + ".new"
            await m.bot.download(m.document, destination=tmp)
            for bid in list(clones):
                await stop_clone(bid, "stopped")
            with _lock:
                _conn.close()
            os.replace(tmp, DB_PATH)
            db_open()
            for x in q("SELECT bot_id FROM clones WHERE status='running'"):
                await start_clone(x["bot_id"])
            await m.answer("✅ Database restored, clones restarted.")

        # ---- Screens: edit text + image of every message from the panel ----
        def sc_wait(prefix):
            def f(m: Message) -> bool:
                w = waiting.get(m.from_user.id)
                return isinstance(w, str) and w.startswith(prefix) and not (m.text and (m.text.startswith("/") or m.text in MENU_BTNS))
            return f

        def sc_menu_view():
            keys = []
            row = []
            for k, (label, _, _) in SCREENS.items():
                row.append(B(label, f"sc:{k}", style="primary"))
                if len(row) == 2:
                    keys.append(row); row = []
            if row:
                keys.append(row)
            keys.append([B("🎬 Player Logo", "sc:logo", style="success")])
            keys.append([B("⬅️ Back", "sc:back", style="danger")])
            return ("🎨 <b>SCREENS &amp; IMAGES</b>\n\n<blockquote>Pick a screen to change its text and/or image. "
                    "Changes apply instantly to the main bot and all clone bots.</blockquote>"), InlineKeyboardMarkup(inline_keyboard=keys)

        def sc_view(name):
            label = SCREENS[name][0]
            has_img = os.path.exists(screen_img_path(name))
            custom_txt = get_set(SCREENS[name][2]) is not None
            t = (f"{label}\n\n<blockquote>Text: <b>{'custom' if custom_txt else 'default'}</b>\n"
                 f"Image: <b>{'custom' if has_img else ('bundled banner' if name == 'welcome' else 'none')}</b></blockquote>")
            return t, InlineKeyboardMarkup(inline_keyboard=[
                [B("✏️ Change Text", f"sc:{name}:text", style="primary"), B("🖼 Change Image", f"sc:{name}:img", style="primary")],
                [B("🗑 Remove Image", f"sc:{name}:rmimg", style="danger"), B("♻️ Reset Text", f"sc:{name}:reset", style="danger")],
                [B("👁 Preview", f"sc:{name}:prev", style="success"), B("⬅️ Back", "sc:menu", style="danger")]])

        async def sc_show(cb: CallbackQuery, t, k):
            try:
                await cb.message.edit_text(t, reply_markup=k)
            except Exception:
                await cb.message.answer(t, reply_markup=k)

        @r.callback_query(F.data.startswith("sc:"), admin_only)
        async def sc_cb(cb: CallbackQuery):
            parts = cb.data.split(":")
            uid = cb.from_user.id
            await cb.answer()
            name = parts[1]
            act = parts[2] if len(parts) > 2 else ""
            if name == "menu":
                return await sc_show(cb, *sc_menu_view())
            if name == "back":
                return await sc_show(cb, "🛡 <b>ADMIN PANEL</b>\n\n<blockquote>Full control of your bot.</blockquote>", panel_kb())
            if name == "logo":
                if act == "img":
                    waiting[uid] = "sc_img:logo"
                    return await cb.message.answer("🎬 Send the new <b>player logo</b> (photo or image file). Shown in the loading screen and header of the Watch player.\n<i>Send /start to cancel.</i>")
                if act == "rm":
                    if os.path.exists(LOGO_IMG):
                        os.remove(LOGO_IMG)
                    return await cb.message.answer("🗑 Player logo removed.")
                t = f"🎬 <b>PLAYER LOGO</b>\n\n<blockquote>Logo: <b>{'custom' if os.path.exists(LOGO_IMG) else ('from WEBAPP_LOGO_URL' if WEBAPP_LOGO_URL else 'default ▶')}</b></blockquote>"
                return await sc_show(cb, t, InlineKeyboardMarkup(inline_keyboard=[
                    [B("🖼 Change Logo", "sc:logo:img", style="primary"), B("🗑 Remove", "sc:logo:rm", style="danger")],
                    [B("⬅️ Back", "sc:menu", style="danger")]]))
            if name not in SCREENS:
                return
            if not act:
                return await sc_show(cb, *sc_view(name))
            if act == "text":
                waiting[uid] = f"sc_text:{name}"
                await cb.message.answer(f"✏️ Send the new text for <b>{SCREENS[name][0]}</b> (HTML allowed). Current text:")
                return await cb.message.answer(screen_text(name), parse_mode=None)
            if act == "img":
                waiting[uid] = f"sc_img:{name}"
                return await cb.message.answer(f"🖼 Send the new image for <b>{SCREENS[name][0]}</b> (photo or image file).\n<i>Send /start to cancel.</i>")
            if act == "rmimg":
                if os.path.exists(screen_img_path(name)):
                    os.remove(screen_img_path(name))
                return await cb.message.answer("🗑 Custom image removed.")
            if act == "reset":
                q("DELETE FROM settings WHERE k=?", (SCREENS[name][2],), commit=True)
                return await cb.message.answer("♻️ Text reset to default.")
            if act == "prev":
                await send_screen(cb.message, name)

        @r.message(F.text, sc_wait("sc_text:"), admin_only)
        async def sc_got_text(m: Message):
            name = waiting.pop(m.from_user.id).split(":", 1)[1]
            put_set(SCREENS[name][2], m.text)
            try:
                await send_screen(m, name)
            except Exception as e:
                return await m.answer(f"⚠️ Saved, but this text has invalid HTML: {html.escape(str(e)[:150])}")
            await m.answer("✅ Text updated.")

        @r.message(F.photo | F.document, sc_wait("sc_img:"), admin_only)
        async def sc_got_img(m: Message):
            name = waiting.pop(m.from_user.id).split(":", 1)[1]
            dest = LOGO_IMG if name == "logo" else screen_img_path(name)
            if not await save_image(m.bot, m, dest):
                waiting[m.from_user.id] = f"sc_img:{name}"
                return await m.answer("❌ That is not an image. Send a photo or an image file.")
            await m.answer("✅ Image updated." + (" Open the Watch player to see it." if name == "logo" else ""))

        @r.callback_query(F.data.startswith("fja:"), admin_only)
        async def fj_admin_cb(cb: CallbackQuery):
            parts = cb.data.split(":")
            act = parts[1]
            uid = cb.from_user.id
            await cb.answer()
            if act == "add":
                waiting[uid] = "fj_add"
                return await cb.message.answer(
                    "➕ <b>ADD CHANNEL / GROUP</b>\n\n<blockquote>1. Add this bot as <b>admin</b> there.\n"
                    "2. Send the <b>@username</b>, the <b>id</b> (-100…) or <b>forward any message</b> from it.</blockquote>\n"
                    "<i>Send /start to cancel.</i>")
            if act == "text":
                waiting[uid] = "fj_text"
                return await cb.message.answer("✏️ Send the new <b>join message</b> (HTML allowed).\n<i>Send /start to cancel.</i>")
            if act == "treset":
                q("DELETE FROM settings WHERE k='fj_text'", commit=True)
            elif act == "toggle":
                put_set("fj_on", "0" if get_set("fj_on") == "1" else "1")
            elif act == "clone":
                put_set("fj_clone", "0" if get_set("fj_clone", "1") == "1" else "1")
            elif act == "rm":
                q("DELETE FROM fjoin WHERE chat_id=?", (int(parts[2]),), commit=True)
            _fj_ok.clear()
            t, k = fj_view()
            try:
                await cb.message.edit_text(t, reply_markup=k)
            except Exception:
                await cb.message.answer(t, reply_markup=k)

        @r.message(wait_for("fj_add"), admin_only)
        async def fj_add_got(m: Message):
            waiting.pop(m.from_user.id, None)
            ref = None
            fo = getattr(m, "forward_origin", None)
            if fo is not None and getattr(fo, "chat", None) is not None:
                ref = fo.chat.id
            elif m.text:
                t = m.text.strip()
                link = re.search(r"t\.me/([A-Za-z0-9_]{4,})/?$", t)
                if link:
                    ref = "@" + link.group(1)
                elif t.lstrip("-").isdigit():
                    ref = int(t)
                elif re.fullmatch(r"@?[A-Za-z0-9_]{4,}", t):
                    ref = "@" + t.lstrip("@")
            if ref is None:
                return await m.answer("❌ Send @username, the id (-100…) or forward a message from the channel.")
            try:
                chat = await m.bot.get_chat(ref)
            except Exception:
                return await m.answer("❌ Channel / group not found. Add the bot as admin there and try again.")
            try:
                mem = await m.bot.get_chat_member(chat.id, m.bot.id)
                if mem.status not in ("administrator", "creator"):
                    raise ValueError
            except Exception:
                return await m.answer("⚠️ Make this bot an <b>admin</b> in that channel / group first, then add it again.")
            link = f"https://t.me/{chat.username}" if chat.username else (getattr(chat, "invite_link", None) or "")
            if not link:
                try:
                    link = await m.bot.export_chat_invite_link(chat.id)
                except Exception:
                    link = ""
            q("INSERT OR REPLACE INTO fjoin VALUES(?,?,?)", (chat.id, chat.title or str(chat.id), link), commit=True)
            _fj_ok.clear()
            await m.answer(f"✅ Added <b>{html.escape(chat.title or str(chat.id))}</b>"
                           + ("" if link else "\n⚠️ No join link available - give the bot the 'invite users' right."))
            t, k = fj_view()
            await m.answer(t, reply_markup=k)

    # ---- Result buttons: re-send file / open built-in web video player ----
    @r.callback_query(F.data.startswith("tb:dl:"))
    async def resend_download(cb: CallbackQuery):
        token = cb.data.split(":", 2)[2]
        row = q("SELECT file_id, filename, user_id FROM file_cache WHERE token=? AND bot_id=?", (token, cb.bot.id), one=True)
        if not row:
            return await cb.answer("This download button has expired. Send the TeraBox link again.", show_alert=True)
        if row["user_id"] != cb.from_user.id and not is_admin(cb.from_user.id):
            return await cb.answer("This button belongs to another user.", show_alert=True)
        await cb.answer("Sending your file…")
        try:
            await cb.message.answer_document(row["file_id"], caption=f"📥 <b>{html.escape(row['filename'])}</b>")
        except Exception as e:
            logging.exception("Cached file resend failed")
            await cb.message.answer(f"❌ Could not resend this file: <code>{html.escape(str(e)[:180])}</code>")

    @r.callback_query(F.data.startswith("tb:cx:"))
    async def cancel_job(cb: CallbackQuery):
        st = jobs.get(cb.data.split(":", 2)[2])
        if not st:
            return await cb.answer("Already finished.", show_alert=True)
        if st.get("uid") != cb.from_user.id and not is_admin(cb.from_user.id):
            return await cb.answer("This download belongs to another user.", show_alert=True)
        st["cancelled"] = True
        t = st.get("task")
        if t:
            t.cancel()
        await cb.answer("Cancelling…")

    # ---- TeraBox downloading ----
    @r.message(F.text.regexp(TERABOX_REGEX))
    async def got_link(m: Message):
        match = TERABOX_REGEX.search(m.text or "")
        url = match.group(0).rstrip(".,)")
        if waiting.get(m.from_user.id) == "terabox_test" and is_admin(m.from_user.id):
            waiting.pop(m.from_user.id, None)
            test_msg = await m.answer("🧪 <b>Testing TeraBoxDevAPI key…</b>")
            try:
                result = await resolve_terabox(url)
                await test_msg.edit_text(
                    "✅ <b>API TEST SUCCESSFUL</b>\n\n"
                    f"📄 File: <code>{html.escape(result['filename'])}</code>\n"
                    f"📦 Size: <code>{hsize(result['size_bytes']) if result['size_bytes'] else 'Unknown'}</code>\n"
                    f"📁 Files found: <code>{result.get('total_files', 1)}</code>\n\n"
                    "The API key is working. No file was downloaded."
                )
            except Exception as e:
                await test_msg.edit_text(f"❌ <b>API TEST FAILED</b>\n<code>{html.escape(str(e)[:300])}</code>")
            return
        wait = await m.answer("🔎 <b>Checking TeraBox share link…</b>")
        try:
            data = await resolve_terabox(url)
        except Exception as e:
            logging.exception("TeraBox resolve failed")
            return await wait.edit_text(f"❌ <b>Could not resolve this link.</b>\n<code>{html.escape(str(e)[:350])}</code>")
        title = data.get("filename") or data.get("title") or "TeraBox file"
        size = int(data.get("size_bytes") or 0)
        direct = data.get("download_url") or data.get("stream_url")
        if not direct:
            return await wait.edit_text("❌ Provider did not return a download URL. Please try again later.")
        size_text = hsize(size) if size else (data.get("size_human") or "Unknown")
        # Ask first: Download (into Telegram) or Watch (our Mini App player).
        pid = uuid.uuid4().hex[:10]
        pending[pid] = {"data": data, "title": title, "size": size, "direct": direct,
                        "uid": m.from_user.id, "created": time.time()}
        too_big = bool(size and size > TG_LIMIT)
        row = [B("⬇️ Download", url=direct, style="success") if too_big
               else B("⬇️ Download", f"tb:go:{pid}", style="success")]
        wb = make_watch_button(data, title, direct)
        if wb:
            row.append(wb)
        note = (f"\n⚠️ Larger than Telegram's upload limit ({hsize(TG_LIMIT)}): <b>Download</b> gives the original link."
                if too_big else "")
        await wait.edit_text(
            f"🎬 <b>{html.escape(title)}</b>\n\n"
            f"<blockquote>📦 Size: <b>{size_text}</b>{note}</blockquote>\n"
            "What would you like to do?\n"
            "⬇️ <b>Download</b> — get the file here in Telegram\n"
            "▶️ <b>Watch</b> — play it now (quality options inside)",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[row]))

    @r.callback_query(F.data.startswith("tb:go:"))
    async def go_download(cb: CallbackQuery):
        d = pending.get(cb.data.split(":", 2)[2])
        if not d or time.time() - d["created"] > 3600:
            return await cb.answer("This option expired. Send the TeraBox link again.", show_alert=True)
        if d["uid"] != cb.from_user.id and not is_admin(cb.from_user.id):
            return await cb.answer("This belongs to another user.", show_alert=True)
        if d.get("started"):
            return await cb.answer("Already started.")
        d["started"] = True
        await cb.answer("Starting download…")
        try:
            await run_download(cb.message, cb.from_user.id, cb.bot.id, cb.message,
                               d["data"], d["title"], d["size"], d["direct"])
        finally:
            pending.pop(cb.data.split(":", 2)[2], None)

    async def run_download(msg: Message, user_id: int, bot_id: int, wait: Message, data: dict, title: str, size: int, direct: str):
        def link_buttons():
            row = [B("⬇️ Download", url=direct, style="success")]
            wb = make_watch_button(data, title, direct)
            if wb:
                row.append(wb)
            return InlineKeyboardMarkup(inline_keyboard=[row])

        uid = uuid.uuid4().hex[:10]
        st = {"stage": "download", "pct": 0.0, "done": 0, "total": size, "speed": None, "eta": None, "title": title}
        jobs[uid] = st
        folder = os.path.join(DOWNLOAD_DIR, uuid.uuid4().hex)
        os.makedirs(folder, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9._ -]", "_", title).strip()[:100] or "terabox_file"
        if not os.path.splitext(safe_name)[1]:
            safe_name += ".mp4"
        path = os.path.join(folder, safe_name)
        st["uid"] = user_id
        cancel_kb = kb([B("✖ Cancel", f"tb:cx:{uid}", style="danger")])
        ui = asyncio.create_task(ui_loop(wait, st, cancel_kb))

        async def work():
            async with sem:
                got = await download_terabox_file(direct, path, st)
                if got <= 0:
                    raise RuntimeError("The provider returned an empty file.")
                st.update(stage="upload", pct=0.0, done=0, total=got, speed=None, eta=None)
                token = uuid.uuid4().hex
                buttons = [B("📥 Download", f"tb:dl:{token}", style="success")]
                wb = make_watch_button(data, title, direct)
                if wb:
                    buttons.append(wb)
                res = await msg.answer_document(
                    ProgressFile(path, st),
                    caption=f"📥 <b>{html.escape(title)}</b>\n⚡ TeraBox Downloader",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]),
                )
                file_id = res.document.file_id if res.document else None
                if file_id:
                    q("INSERT OR REPLACE INTO file_cache(token,bot_id,user_id,file_id,filename,created) VALUES(?,?,?,?,?,?)",
                      (token, bot_id, user_id, file_id, title, int(time.time())), commit=True)
        task = asyncio.create_task(work())
        st["task"] = task
        try:
            try:
                await task
            except asyncio.CancelledError:
                if not st.get("cancelled"):
                    task.cancel()
                    raise
                st["end"] = True
                await asyncio.gather(ui, return_exceptions=True)
                return await wait.edit_text("🛑 <b>Cancelled.</b>\nThe download was stopped.")
            q("INSERT INTO downloads VALUES(?,?,?,?)", (user_id, bot_id, "v", int(time.time())), commit=True)
            st["end"] = True
            await ui
            try:
                await wait.edit_text("✅ <b>Done!</b>")
            except Exception:
                pass
        except Exception as e:
            st["end"] = True
            await asyncio.gather(ui, return_exceptions=True)
            logging.exception("TeraBox download/upload failed")
            err = html.escape(str(e)[:250])
            what = ("Telegram could not accept this file (it may be too large)" if st.get("stage") == "upload"
                    else "Downloading from the TeraBox server failed")
            await wait.edit_text(
                f"⚠️ <b>{what}.</b>\n<code>{err}</code>\n\n"
                "You can still use the buttons below:",
                reply_markup=link_buttons())
        finally:
            st["end"] = True
            jobs.pop(uid, None)
            shutil.rmtree(folder, ignore_errors=True)

    @r.message()
    async def fallback(m: Message):
        await m.answer("Send a valid public TeraBox share link 🔗")

    return r


def build_dispatcher(is_clone: bool) -> Dispatcher:
    dp = Dispatcher()
    dp.include_router(build_router(is_clone))
    return dp


# ---------------- STARTUP ----------------
async def health(_request):
    return web.Response(text="Bot is running")


async def validate_telegram_init_data(init_data: str):
    # Verify Telegram Mini App identity server-side; never trust initDataUnsafe alone.
    if not init_data:
        return None
    token = (get_set("main_bot_token") or BOT_TOKEN).strip()
    if not token:
        return None
    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = values.pop("hash", "")
        if not received_hash:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return None
        auth_date = int(values.get("auth_date", "0"))
        if auth_date <= 0 or time.time() - auth_date > 86400 or auth_date > time.time() + 60:
            return None
        user = json.loads(values.get("user", "{}"))
        return user if isinstance(user, dict) and user.get("id") else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


async def miniapp_auth(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid request"}, status=400)
    user = await validate_telegram_init_data(str(body.get("initData", "")))
    if not user:
        return web.json_response({"ok": False, "error": "Telegram authentication failed. Open this player from the Telegram bot."}, status=401)
    return web.json_response({"ok": True, "user": {
        "id": user.get("id"), "first_name": user.get("first_name", "User"),
        "last_name": user.get("last_name", ""), "username": user.get("username", ""),
        "photo_url": user.get("photo_url", "")
    }})


WATCH_TPL = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#05061a"><title>__TITLE__</title>
<style>
:root{--c:#48f5ff;--p:#ff4edb;--v:#8a5cff;--vh:100vh}
@supports(height:100dvh){:root{--vh:100dvh}}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;min-height:100%;background:#05061a;color:#f4f7ff;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
html.nofs,html.nofs body{overflow:hidden;height:100%}
body{padding:calc(14px + env(safe-area-inset-top)) 14px calc(20px + env(safe-area-inset-bottom));display:flex;justify-content:center}
.bg{position:fixed;inset:0;z-index:-1;overflow:hidden;background:radial-gradient(ellipse at 50% 0,#10163a,#05061a 70%)}
.bg i{position:absolute;width:62vmax;height:62vmax;border-radius:50%;filter:blur(60px);opacity:.5;animation:fl 20s ease-in-out infinite alternate;will-change:transform}
.bg i:nth-child(1){background:radial-gradient(circle,#00e5ff,transparent 65%);left:-22vmax;top:-22vmax}
.bg i:nth-child(2){background:radial-gradient(circle,#ff2bd6,transparent 65%);right:-28vmax;top:8vmax;animation-duration:25s;animation-delay:-7s}
.bg i:nth-child(3){background:radial-gradient(circle,#6a3dff,transparent 65%);left:5vmax;bottom:-34vmax;animation-duration:29s;animation-delay:-12s}
@keyframes fl{to{transform:translate(20vmax,14vmax) scale(1.3)}}
.grid{position:absolute;left:-50%;right:-50%;bottom:0;height:55%;background-image:linear-gradient(rgba(72,245,255,.16) 1px,transparent 1px),linear-gradient(90deg,rgba(72,245,255,.16) 1px,transparent 1px);background-size:46px 46px;transform:perspective(420px) rotateX(63deg);transform-origin:bottom;animation:gr 2.4s linear infinite;-webkit-mask-image:linear-gradient(transparent,#000);mask-image:linear-gradient(transparent,#000)}
@keyframes gr{to{background-position:0 46px}}

/* ---------- premium splash ---------- */
.splash{position:fixed;inset:0;z-index:999;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:0;background:radial-gradient(ellipse at 50% 38%,#151b4d 0,#080a26 55%,#05061a 100%);transition:opacity .7s cubic-bezier(.4,0,.2,1),visibility .7s,transform .7s cubic-bezier(.4,0,.2,1);overflow:hidden}
.splash.hide{opacity:0;visibility:hidden;transform:scale(1.06);pointer-events:none}
.splash:before,.splash:after{content:"";position:absolute;width:70vmax;height:70vmax;border-radius:50%;filter:blur(70px);opacity:.35;animation:fl 14s ease-in-out infinite alternate}
.splash:before{background:radial-gradient(circle,#00e5ff,transparent 65%);left:-30vmax;top:-30vmax}
.splash:after{background:radial-gradient(circle,#ff2bd6,transparent 65%);right:-32vmax;bottom:-32vmax;animation-delay:-6s}
.sc{position:relative;z-index:1;display:flex;flex-direction:column;align-items:center;animation:rise .9s cubic-bezier(.2,.8,.2,1) both}
@keyframes rise{from{opacity:0;transform:translateY(18px) scale(.96)}to{opacity:1;transform:none}}
.orb{position:relative;width:148px;height:148px;display:grid;place-items:center}
.orb .h{position:absolute;inset:-18px;border-radius:50%;background:radial-gradient(circle,#48f5ff55,transparent 68%);animation:pulse 2.4s ease-in-out infinite}
.orb .r1,.orb .r2{position:absolute;inset:0;border-radius:50%;padding:3px;-webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;mask-composite:exclude}
.orb .r1{background:conic-gradient(from 0deg,transparent 0,var(--c) 30%,var(--v) 60%,var(--p) 85%,transparent);animation:sp 1.5s linear infinite;filter:drop-shadow(0 0 10px #48f5ffaa)}
.orb .r2{inset:11px;padding:2px;background:conic-gradient(from 180deg,transparent 0,var(--p) 35%,var(--c) 70%,transparent);animation:sp 2.6s linear infinite reverse;opacity:.7}
@keyframes sp{to{transform:rotate(360deg)}}
@keyframes pulse{0%,100%{transform:scale(.92);opacity:.55}50%{transform:scale(1.08);opacity:1}}
.lg{width:96px;height:96px;border-radius:50%;overflow:hidden;display:grid;place-items:center;background:#0c1030;font-size:36px;color:#fff;box-shadow:inset 0 0 0 1px #ffffff1a,0 8px 30px #000a}
.orb .lg{animation:flt 3.2s ease-in-out infinite}
@keyframes flt{0%,100%{transform:translateY(0)}50%{transform:translateY(-4px)}}
.lg img{width:100%;height:100%;object-fit:cover}
.sn{margin-top:34px;font-weight:900;letter-spacing:.42em;padding-left:.42em;font-size:15px;background:linear-gradient(90deg,#fff,var(--c),var(--p),#fff);background-size:250% 100%;-webkit-background-clip:text;background-clip:text;color:transparent;animation:shine 3s linear infinite}
@keyframes shine{to{background-position:-250% 0}}
.sub{margin-top:8px;font-size:10px;letter-spacing:.3em;padding-left:.3em;color:#9fb4e8;opacity:.75}
.pgw{margin-top:30px;width:min(230px,62vw);height:5px;border-radius:5px;background:#ffffff1c;overflow:hidden;position:relative}
.pgb{height:100%;width:6%;border-radius:5px;background:linear-gradient(90deg,var(--c),var(--v),var(--p));box-shadow:0 0 14px #48f5ffaa;transition:width .45s ease;position:relative;overflow:hidden}
.pgb:after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,#ffffff77,transparent);transform:translateX(-100%);animation:sw 1.2s ease-in-out infinite}
@keyframes sw{to{transform:translateX(100%)}}
.st{margin-top:14px;font-size:11px;letter-spacing:.14em;color:#cfe7ff;min-height:16px;text-align:center}

.shell{width:100%;max-width:900px}
.bar{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:14px}
.brand{display:flex;align-items:center;gap:9px;font-weight:900;letter-spacing:.14em;font-size:12px;color:var(--c);text-shadow:0 0 12px #48f5ff80}
.brand .lg{width:34px;height:34px;font-size:16px;border:1px solid #48f5ff55;box-shadow:none}.brand b{color:var(--p)}
.chip{display:flex;align-items:center;gap:8px;padding:5px 12px 5px 5px;border-radius:99px;background:#0d1230cc;border:1px solid #48f5ff44;max-width:58%}
.chip img,.chip .av{width:28px;height:28px;border-radius:50%;object-fit:cover;background:linear-gradient(135deg,var(--c),var(--p));display:grid;place-items:center;color:#06101a;font-weight:900;font-size:13px;flex:none}
.chip div{min-width:0}.chip .n{font-size:12px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.chip .s{font-size:9px;color:var(--c);letter-spacing:.06em}
/* no backdrop-filter here: it would trap position:fixed children */
.card{padding:14px;border-radius:22px;background:linear-gradient(150deg,#141c40f2,#0b0b24f5);border:1px solid #48f5ff33;box-shadow:0 20px 60px #0009,0 0 40px #48f5ff14}
.eb{font-size:10px;font-weight:900;letter-spacing:.2em;color:var(--p);margin:2px 2px 6px}
h1{font-size:15px;line-height:1.35;margin:0 2px 12px;overflow-wrap:anywhere;font-weight:700}

/* ---------- player ---------- */
.box{position:relative;background:#000;border-radius:16px;overflow:hidden;aspect-ratio:16/9;box-shadow:0 0 0 1px #48f5ff40,0 0 30px #48f5ff1f;user-select:none;-webkit-user-select:none;touch-action:manipulation}
.box:fullscreen{border-radius:0;aspect-ratio:auto;width:100%;height:100%}
.box:-webkit-full-screen{border-radius:0;aspect-ratio:auto;width:100%;height:100%}
.box.pfs{position:fixed;left:0;top:0;width:100vw;height:var(--vh);z-index:900;border-radius:0;aspect-ratio:auto;box-shadow:none}
.box.pfs.rot{width:var(--vh);height:100vw;left:100%;top:0;transform:rotate(90deg);transform-origin:top left}
video{width:100%;height:100%;object-fit:contain;background:#000;display:block}
.surf{position:absolute;inset:0}
.top,.ctl{position:absolute;left:0;right:0;transition:opacity .25s}
.top{top:0;padding:10px 14px 24px;font-size:13px;font-weight:600;background:linear-gradient(rgba(0,0,0,.7),transparent);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;pointer-events:none}
.ctl{bottom:0;padding:26px 10px 6px;background:linear-gradient(transparent,rgba(0,0,0,.85))}
.box.pfs .ctl{padding-bottom:calc(10px + env(safe-area-inset-bottom))}
.box.pfs .top{padding-top:calc(10px + env(safe-area-inset-top))}
.box.hide .top,.box.hide .ctl,.box.hide .big{opacity:0;pointer-events:none}
.big{position:absolute;left:50%;top:50%;width:64px;height:64px;margin:-32px;border-radius:50%;border:0;background:#000a;color:#fff;display:grid;place-items:center;cursor:pointer;box-shadow:0 0 24px #48f5ff66;transition:opacity .25s}
.box.bf .big,.box.er .big{display:none}
.sk{position:relative;height:24px;display:flex;align-items:center;touch-action:none;cursor:pointer}
.sk>*{position:absolute;left:0;height:4px;border-radius:4px}
.sk .t{right:0;background:#ffffff40}.sk .b{width:0;background:#ffffff70}.sk .p{width:0;background:linear-gradient(90deg,var(--c),var(--p))}
.sk .k{width:14px;height:14px;border-radius:50%;background:#fff;box-shadow:0 0 10px var(--c);transform:translateX(-50%)}
.row{display:flex;align-items:center;gap:2px}
.ib{background:none;border:0;color:#fff;min-width:40px;height:40px;display:grid;place-items:center;cursor:pointer;font-size:12px;font-weight:700}
.ib svg{width:24px;height:24px;fill:#fff}
.tm{font-size:12px;opacity:.9;flex:1;padding-left:4px}
.menu{position:absolute;right:8px;bottom:68px;min-width:170px;max-height:70%;overflow:auto;padding:8px;border-radius:14px;background:#0a0e2af2;border:1px solid #48f5ff44;display:none}
.menu.on{display:block}.menu h4{margin:6px 8px 4px;font-size:10px;letter-spacing:.15em;color:var(--p)}
.menu button{display:block;width:100%;text-align:left;background:none;border:0;color:#fff;padding:9px 10px;border-radius:9px;font-size:13px;cursor:pointer}
.menu button.on{background:linear-gradient(100deg,#087e9166,#6331a066);color:var(--c);font-weight:700}
/* buffering overlay */
.bo{position:absolute;inset:0;display:none;flex-direction:column;align-items:center;justify-content:center;gap:12px;pointer-events:none;background:radial-gradient(circle,#0006,#000a)}
.box.bf .bo{display:flex}
.bo .o{position:relative;width:64px;height:64px}
.bo .o:before,.bo .o:after{content:"";position:absolute;inset:0;border-radius:50%;padding:3px;-webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;mask-composite:exclude}
.bo .o:before{background:conic-gradient(from 0deg,transparent 0,var(--c) 40%,var(--p) 85%,transparent);animation:sp .9s linear infinite;filter:drop-shadow(0 0 8px #48f5ffaa)}
.bo .o:after{inset:9px;padding:2px;background:conic-gradient(from 180deg,transparent 0,var(--v) 50%,transparent);animation:sp 1.6s linear infinite reverse;opacity:.8}
.bo .t{font-size:11px;letter-spacing:.2em;color:#dff6ff;text-shadow:0 0 10px #000}
.fl{position:absolute;top:50%;margin-top:-26px;padding:12px 16px;border-radius:30px;background:#000a;font-weight:800;font-size:14px;opacity:0;pointer-events:none}
.fl.a{animation:fa .6s}.fl.l{left:12%}.fl.r{right:12%}
@keyframes fa{0%{opacity:1;transform:scale(.9)}100%{opacity:0;transform:scale(1.15)}}
.err{position:absolute;inset:0;display:none;place-items:center;text-align:center;padding:20px;font-size:13px;line-height:1.6;background:#000e;color:#ffb3ec}
.box.er .err{display:grid}
.err button{margin-top:12px;padding:9px 22px;border-radius:99px;border:0;font-weight:800;letter-spacing:.08em;color:#06101a;background:linear-gradient(90deg,var(--c),var(--p));cursor:pointer}
.hint{color:#9ba8c7;font-size:11px;text-align:center;margin:12px 4px 0}
@media(prefers-reduced-motion:reduce){*{animation-duration:.01s!important}}
</style></head><body>
<div class="bg"><i></i><i></i><i></i><div class="grid"></div></div>
<div id="splash" class="splash"><div class="sc">
<div class="orb"><div class="h"></div><div class="r1"></div><div class="r2"></div><div class="lg">__LOGO__</div></div>
<div class="sn">TERABOX PLAYER</div><div class="sub">PREMIUM STREAMING</div>
<div class="pgw"><div id="pgb" class="pgb"></div></div><div id="st" class="st">Starting…</div>
</div></div>
<main class="shell">
<header class="bar"><div class="brand"><div class="lg">__LOGO__</div><span>TERABOX <b>PLAYER</b></span></div>
<div class="chip"><img id="av" alt="" style="display:none"><span id="avf" class="av">?</span><div><div id="pn" class="n">Connecting…</div><div id="ps" class="s">TELEGRAM</div></div></div></header>
<section class="card"><div class="eb">NOW PLAYING · __KIND__</div><h1>__TITLE__</h1>
<div id="box" class="box bf">
<video id="v" playsinline webkit-playsinline x-webkit-airplay="allow" preload="auto"></video>
<div id="surf" class="surf"></div>
<div class="bo"><div class="o"></div></div>
<div id="fl" class="fl"></div>
<div class="top">__TITLE__</div>
<button id="big" class="big" aria-label="Play"><svg width="30" height="30" viewBox="0 0 24 24" fill="#fff"><path id="bp" d="M8 5v14l11-7z"/></svg></button>
<div class="ctl">
<div id="sk" class="sk"><div class="t"></div><div id="bf" class="b"></div><div id="pl" class="p"></div><div id="kn" class="k"></div></div>
<div class="row"><button id="pp" class="ib" aria-label="Play"><svg viewBox="0 0 24 24"><path id="pi" d="M8 5v14l11-7z"/></svg></button>
<span id="tm" class="tm">0:00 / 0:00</span>
<button id="gear" class="ib" aria-label="Settings">⚙ <span id="ql" style="margin-left:4px"></span></button>
<button id="fsb" class="ib" aria-label="Fullscreen"><svg viewBox="0 0 24 24"><path id="fi" d="M5 5h5v2H7v3H5zM14 5h5v5h-2V7h-3zM5 14h2v3h3v2H5zM17 14h2v5h-5v-2h3z"/></svg></button></div></div>
<div id="menu" class="menu"></div>
<div class="err" id="err"><div>⚠️ This video could not be played.<br>The stream may have expired or the format is unsupported.<br>Try again, or use the <b>Download</b> button in the bot.<br><button id="retry">RETRY</button></div></div>
</div>
<p class="hint">Double-tap left / right to skip 10 seconds · ⚙ for quality and speed</p>
</section></main>
__HLS__
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<script>
const $=i=>document.getElementById(i),tg=window.Telegram&&window.Telegram.WebApp,v=$('v'),box=$('box'),SRC=__SRC__,T='__TOKEN__';
if(tg){try{tg.ready();tg.expand();tg.setHeaderColor('#05061a');tg.setBackgroundColor('#05061a')}catch(e){}}

/* ---------- splash: progress is tied to real loading ---------- */
const sp=$('splash'),t0=Date.now(),gate={auth:false,vid:true};let pg=6,closed=false;
function prog(n,txt){pg=Math.max(pg,Math.min(100,n));$('pgb').style.width=pg+'%';if(txt)$('st').textContent=txt}
function maybeClose(){if(closed||!gate.auth||!gate.vid)return;closed=true;prog(100,'Ready');setTimeout(()=>sp.classList.add('hide'),Math.max(250,1100-(Date.now()-t0)))}
setInterval(()=>{if(!closed&&pg<88)prog(pg+(88-pg)*.035)},250);
setTimeout(()=>{gate.auth=true;maybeClose()},3500); /* never block the player */
prog(14,'Starting…');

let hls=null,cur=0,ht,bto,PL='M8 5v14l11-7z',PA='M6 5h4v14H6zM14 5h4v14h-4z';
const fmt=s=>{s=Math.max(0,s|0);const h=s/3600|0,m=(s%3600)/60|0,x=s%60;return(h?h+':'+String(m).padStart(2,'0'):m)+':'+String(x).padStart(2,'0')};
function setBf(on){box.classList.toggle('bf',on);clearTimeout(bto);
 if(on&&v.readyState<1)bto=setTimeout(()=>{if(v.readyState<1)fail()},SRC.length>1?20000:40000)} /* silent watchdog: real failure -> Retry screen */
let tried=new Set();
function fail(){tried.add(cur);const n=SRC.findIndex((x,i)=>!tried.has(i));
 if(n>=0){load(n,false);return} /* try the next quality automatically instead of spinning forever */
 setBf(false);box.classList.add('er')}
function load(i,keep){const s=SRC[i],t=keep?v.currentTime:0,was=!keep||!v.paused;cur=i;
 if(hls){hls.destroy();hls=null}box.classList.remove('er');setBf(true);
 const f=()=>{v.removeEventListener('loadedmetadata',f);if(t)v.currentTime=t;if(was)v.play().catch(()=>{})};v.addEventListener('loadedmetadata',f);
 if(s.hls&&window.Hls&&Hls.isSupported()){hls=new Hls({enableWorker:true,maxBufferLength:30});
  hls.on(Hls.Events.ERROR,(e,d)=>{if(d&&d.fatal)fail()});hls.loadSource(s.url);hls.attachMedia(v)}
 else{v.src=s.hls?s.url:'/watch/'+T+'/stream?q='+i;v.load()}
 $('ql').textContent=SRC.length>1?SRC[i].label:'';menu()}
function show(){box.classList.remove('hide');clearTimeout(ht);if(!v.paused)ht=setTimeout(hide,3200)}
function hide(){$('menu').classList.remove('on');box.classList.add('hide')}
function tog(){v.paused?v.play().catch(()=>{}):v.pause()}
function icons(){const d=v.paused?PL:PA;$('pi').setAttribute('d',d);$('bp').setAttribute('d',d);show()}
function upd(){const d=v.duration||0,p=d?v.currentTime/d*100:0;$('pl').style.width=p+'%';$('kn').style.left=p+'%';
 try{const b=v.buffered;if(b.length&&d)$('bf').style.width=(b.end(b.length-1)/d*100)+'%'}catch(e){}$('tm').textContent=fmt(v.currentTime)+' / '+fmt(d)}
['timeupdate','progress','durationchange'].forEach(e=>v.addEventListener(e,upd));
['play','pause','ended'].forEach(e=>v.addEventListener(e,icons));
['waiting','stalled','seeking'].forEach(e=>v.addEventListener(e,()=>setBf(true)));
['playing','canplay','seeked'].forEach(e=>v.addEventListener(e,()=>setBf(false)));
v.addEventListener('error',fail);
$('retry').onclick=e=>{e.stopPropagation();tried=new Set();load(START,false)};
$('pp').onclick=$('big').onclick=e=>{e.stopPropagation();tog()};

/* rotation-aware pointer position (0..1) along an element's own x axis */
function fx(e,el){const r=el.getBoundingClientRect(),rot=box.classList.contains('rot');return Math.min(1,Math.max(0,rot?(e.clientY-r.top)/r.height:(e.clientX-r.left)/r.width))}
let lt=0,lx=0,tt;
$('surf').addEventListener('click',e=>{const x=fx(e,box),n=Date.now();
 if(n-lt<300&&Math.abs(x-lx)<.25){clearTimeout(tt);lt=0;const L=x<.5;v.currentTime=Math.max(0,v.currentTime+(L?-10:10));const f=$('fl');f.className='fl '+(L?'l':'r');f.textContent=L?'⏪ 10s':'10s ⏩';void f.offsetWidth;f.classList.add('a');show()}
 else{lt=n;lx=x;tt=setTimeout(()=>{$('menu').classList.remove('on');box.classList.contains('hide')||v.paused?show():hide()},300)}});
const sk=$('sk');let dr=false;const sv=e=>{const p=fx(e,sk);if(v.duration)v.currentTime=p*v.duration;upd();show()};
sk.addEventListener('pointerdown',e=>{dr=true;sk.setPointerCapture(e.pointerId);sv(e)});sk.addEventListener('pointermove',e=>{if(dr)sv(e)});sk.addEventListener('pointerup',()=>dr=false);sk.addEventListener('pointercancel',()=>dr=false);
function menu(){const m=$('menu');let h='';if(SRC.length>1){h+='<h4>QUALITY</h4>'+SRC.map((s,i)=>'<button data-q="'+i+'" class="'+(i==cur?'on':'')+'">'+s.label+'</button>').join('')}
 h+='<h4>SPEED</h4>'+[.5,.75,1,1.25,1.5,2].map(r=>'<button data-s="'+r+'" class="'+(v.playbackRate==r?'on':'')+'">'+(r==1?'Normal':r+'x')+'</button>').join('');m.innerHTML=h}
$('menu').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;if(b.dataset.q!=null){tried=new Set();load(+b.dataset.q,true)}if(b.dataset.s)v.playbackRate=+b.dataset.s;menu();$('menu').classList.remove('on')});
$('gear').onclick=e=>{e.stopPropagation();menu();$('menu').classList.toggle('on');show()};

/* ---------- fullscreen: native -> in-page (reparented to <body>) fallback ---------- */
const FE=()=>document.fullscreenElement||document.webkitFullscreenElement;
let ph=null,lockedOK=false;
const isFS=()=>!!FE()||box.classList.contains('pfs');
function rot(){if(!box.classList.contains('pfs'))return;box.classList.toggle('rot',innerHeight>innerWidth&&!lockedOK)}
async function lockLand(){lockedOK=false;try{await screen.orientation.lock('landscape');lockedOK=true}catch(e){}}
function pEnter(){
 ph=document.createComment('player');box.parentNode.insertBefore(ph,box);document.body.appendChild(box); /* escape .card so fixed positioning covers the screen */
 box.classList.add('pfs');document.documentElement.classList.add('nofs');
 try{tg&&tg.requestFullscreen&&tg.isVersionAtLeast&&tg.isVersionAtLeast('8.0')&&tg.requestFullscreen()}catch(e){}
 lockLand().then(rot);rot();fsui();show()}
function pExit(){
 box.classList.remove('pfs','rot');document.documentElement.classList.remove('nofs');
 if(ph&&ph.parentNode){ph.parentNode.replaceChild(box,ph);ph=null}
 try{tg&&tg.isFullscreen&&tg.exitFullscreen()}catch(e){}
 try{screen.orientation.unlock()}catch(e){}lockedOK=false;fsui();show()}
async function fs(){const d=document;
 if(box.classList.contains('pfs')){pExit();return}
 if(FE()){(d.exitFullscreen||d.webkitExitFullscreen).call(d);return}
 const wt=ms=>new Promise(r=>setTimeout(r,ms));
 const rq=box.requestFullscreen||box.webkitRequestFullscreen;
 if(rq){try{await rq.call(box);await wt(200);if(FE()){lockLand();return}}catch(e){}}
 const vr=v.requestFullscreen||v.webkitRequestFullscreen; /* real fullscreen of the <video>: hides every Telegram bar */
 if(vr){try{v.controls=true;await vr.call(v);await wt(200);if(FE()){lockLand();return}}catch(e){}v.controls=false}
 if(v.webkitEnterFullscreen){try{v.webkitEnterFullscreen();await wt(250);if(v.webkitDisplayingFullscreen)return}catch(e){}}
 pEnter()}
function fsui(){const on=isFS();if(!FE())v.controls=false;$('fi').setAttribute('d',on?'M9 5h2v6H5V9h4zM13 5h2v4h4v2h-6zM5 13h6v6H9v-4H5zM13 13h6v2h-4v4h-2z':'M5 5h5v2H7v3H5zM14 5h5v5h-2V7h-3zM5 14h2v3h3v2H5zM17 14h2v5h-5v-2h3z');if(!on){try{screen.orientation.unlock()}catch(e){}lockedOK=false}}
$('fsb').onclick=e=>{e.stopPropagation();fs()};
['fullscreenchange','webkitfullscreenchange'].forEach(e=>document.addEventListener(e,fsui));
addEventListener('resize',rot);addEventListener('orientationchange',()=>setTimeout(rot,200));
v.addEventListener('dblclick',e=>e.preventDefault());
addEventListener('keydown',e=>{if(e.key==='f'||e.key==='F')fs();else if(e.key===' '){e.preventDefault();tog()}else if(e.key==='ArrowRight')v.currentTime+=10;else if(e.key==='ArrowLeft')v.currentTime-=10;else if(e.key==='Escape'&&box.classList.contains('pfs'))pExit()});

async function login(){
 if(!tg||!tg.initData){$('pn').textContent='Open inside Telegram';$('ps').textContent='LOGIN REQUIRED';gate.auth=true;return maybeClose()}
 prog(20,'Verifying your account…');
 try{const r=await fetch('/api/miniapp/auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({initData:tg.initData})}),d=await r.json();if(!r.ok||!d.ok)throw new Error(d.error||'Login failed');
  const u=d.user;$('pn').textContent=u.username?'@'+u.username:[u.first_name,u.last_name].filter(Boolean).join(' ')||'User';$('ps').textContent='● VERIFIED';
  if(u.photo_url){$('av').src=u.photo_url;$('av').style.display='block';$('avf').style.display='none'}else $('avf').textContent=(u.first_name||'T')[0].toUpperCase();prog(45)}
 catch(e){$('pn').textContent='Login failed';$('ps').textContent='ERROR'}
 gate.auth=true;maybeClose()}
const START=Math.max(0,SRC.findIndex(x=>x.hls)); /* HLS starts fastest, so prefer it when offered */
load(START,false);icons();login();
</script></body></html>
'''


async def watch_page(request):
    token = request.match_info["token"]
    item = WATCH_LINKS.get(token)
    if not item or time.time() - item["created"] > 6 * 3600:
        WATCH_LINKS.pop(token, None)
        return web.Response(text="This player link has expired. Please send the TeraBox link again.", status=404)
    sources = item.get("sources") or [{"label": "Auto", "url": item["url"], "hls": False}]
    src_json = json.dumps([{"label": x["label"], "hls": bool(x.get("hls")), "url": x["url"] if x.get("hls") else ""} for x in sources]).replace("</", "<\\/")
    if os.path.exists(LOGO_IMG):
        logo = f'<img src="/logo?v={int(os.path.getmtime(LOGO_IMG))}" alt="" onerror="this.remove()">'
    elif WEBAPP_LOGO_URL:
        logo = f'<img src="{html.escape(WEBAPP_LOGO_URL, quote=True)}" alt="" onerror="this.remove()">'
    else:
        logo = "▶"
    hls = ('<script src="https://cdnjs.cloudflare.com/ajax/libs/hls.js/1.5.17/hls.min.js"></script>'
           if any(x.get("hls") for x in sources) else "")
    page = (WATCH_TPL.replace("__TITLE__", html.escape(item["title"])).replace("__TOKEN__", token)
            .replace("__SRC__", src_json).replace("__LOGO__", logo)
            .replace("__KIND__", item.get("kind", "video").upper()).replace("__HLS__", hls))
    return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store"})


_STREAM_SESSION = None


def stream_session() -> aiohttp.ClientSession:
    global _STREAM_SESSION
    if _STREAM_SESSION is None or _STREAM_SESSION.closed:
        _STREAM_SESSION = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, connect=30, sock_read=120),
            connector=aiohttp.TCPConnector(limit=0, ttl_dns_cache=300, keepalive_timeout=60))
    return _STREAM_SESSION


async def watch_stream(request):
    token = request.match_info["token"]
    item = WATCH_LINKS.get(token)
    if not item or time.time() - item["created"] > 6 * 3600:
        WATCH_LINKS.pop(token, None)
        return web.Response(status=404, text="Watch link expired")
    headers = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"}
    if request.headers.get("Range"):
        headers["Range"] = request.headers["Range"]
    session = stream_session()
    try:
        srcs = item.get("sources") or [{"url": item["url"]}]
        try:
            qi = max(0, min(len(srcs) - 1, int(request.query.get("q", "0"))))
        except ValueError:
            qi = 0
        upstream = await session.get(srcs[qi]["url"], headers=headers, allow_redirects=True)
    except Exception:
        return web.Response(status=502, text="Unable to open the video stream")
    response_headers = {}
    for key in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        if upstream.headers.get(key):
            response_headers[key] = upstream.headers[key]
    if "octet-stream" in response_headers.get("Content-Type", "application/octet-stream"):
        response_headers["Content-Type"] = "video/mp4"
    response_headers["Cache-Control"] = "no-store"
    response_headers.setdefault("Accept-Ranges", "bytes")
    response_headers["X-Accel-Buffering"] = "no"
    downstream = web.StreamResponse(status=upstream.status, headers=response_headers)
    try:
        await downstream.prepare(request)
        async for chunk in upstream.content.iter_chunked(256 * 1024):  # small chunks = faster first frame
            await downstream.write(chunk)
        await downstream.write_eof()
    except (ConnectionResetError, asyncio.CancelledError, aiohttp.ClientError, asyncio.TimeoutError):
        pass
    finally:
        upstream.release()
    return downstream


async def logo_route(_request):
    if not os.path.exists(LOGO_IMG):
        return web.Response(status=404)
    with open(LOGO_IMG, "rb") as f:
        data = f.read()
    ctype = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
    return web.Response(body=data, content_type=ctype, headers={"Cache-Control": "public, max-age=3600"})


async def start_web():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_get("/logo", logo_route)
    app.router.add_get("/watch/{token}", watch_page)
    app.router.add_post("/api/miniapp/auth", miniapp_auth)
    app.router.add_get("/watch/{token}/stream", watch_stream)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def keep_alive():
    if not SELF_URL:
        return
    while True:
        await asyncio.sleep(600)
        try:
            async with aiohttp.ClientSession() as s:
                await s.get(SELF_URL + "/health", timeout=aiohttp.ClientTimeout(total=20))
        except Exception as e:
            logging.warning(f"keep-alive failed: {e}")


async def main():
    global MAIN_USERNAME, MAIN_BOT, BOT_TOKEN
    BOT_TOKEN = (get_set("main_bot_token") or BOT_TOKEN).strip()
    if not BOT_TOKEN:
        raise SystemExit("Initial BOT_TOKEN is missing. Set it once in Render -> Environment, then use Admin Panel -> Main Bot Token.")
    await start_web()
    asyncio.create_task(keep_alive())
    bot = new_bot(BOT_TOKEN)
    MAIN_BOT = bot
    MAIN_USERNAME = (await bot.get_me()).username
    await bot.delete_webhook(drop_pending_updates=True)
    setup = [(bot.set_my_commands, (COMMANDS,))]
    if get_set("bot_name") != BOT_NAME:
        setup.insert(0, (bot.set_my_name, (BOT_NAME,)))
    for fn, args in setup:
        try:
            await fn(*args)
            if fn == bot.set_my_name:
                put_set("bot_name", BOT_NAME)
        except Exception as e:
            logging.warning(f"setup failed: {e}")
    for x in q("SELECT bot_id FROM clones WHERE status='running'"):  # restore clones after restart
        try:
            await start_clone(x["bot_id"])
        except Exception as e:
            logging.warning(f"clone {x['bot_id']} failed: {e}")
    await build_dispatcher(is_clone=False).start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
