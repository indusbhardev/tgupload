import os
import re
import time
import math
import uuid
import base64
import asyncio
import logging
import mimetypes
import urllib.parse
import imageio_ffmpeg
import yt_dlp

# Enable logging so Pyrogram/Pyrofork dispatcher errors are always visible in Render Logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("bot")

# CRITICAL FIX FOR PYTHON 3.14+:
# Create and register the event loop BEFORE importing Pyrogram
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

from aiohttp import web, ClientSession, ClientTimeout
from pyrogram import Client, filters, idle
from pyrogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CallbackQuery,
)
from pyrogram.errors import FloodWait, RPCError

# ==================== CONFIGURATION ====================
API_ID_RAW = os.environ.get("API_ID", "0").strip()
API_ID = int(API_ID_RAW) if API_ID_RAW.isdigit() else 0
API_HASH = os.environ.get("API_HASH", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "8080"))

RENDER_EXTERNAL_URL = (
    os.environ.get("BASE_URL")
    or os.environ.get("RENDER_EXTERNAL_URL")
    or ""
).rstrip("/")
DETECTED_BASE_URL = ""

DOWNLOAD_DIR = "./downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()

ACTIVE_TASKS = set()
# Stores pending HLS quality selections:
# {session_id: {"url": str, "chat_id": int, "msg_id": int, "status_msg": Message, "qualities": dict}}
PENDING_HLS = {}

app = Client(
    "url_uploader_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
    workers=16,
)


# ==================== HELPER FUNCTIONS ====================
def get_base_url() -> str:
    return RENDER_EXTERNAL_URL or DETECTED_BASE_URL


def human_readable_size(size_bytes: int) -> str:
    if size_bytes is None or size_bytes <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    i = int(math.floor(math.log(size_bytes, 1024)))
    p = math.pow(1024, i)
    return f"{round(size_bytes / p, 2)} {units[i]}"


def format_time(seconds: float) -> str:
    if seconds <= 0 or math.isinf(seconds) or math.isnan(seconds):
        return "0s"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}h {m}m {s}s"
    if m > 0:
        return f"{m}m {s}s"
    return f"{s}s"


def extract_filename(url: str, headers: dict) -> str:
    cd = headers.get("Content-Disposition", "")
    if cd:
        match = re.findall(
            r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';\r\n]+)',
            cd,
            flags=re.IGNORECASE,
        )
        if match:
            return urllib.parse.unquote(match[0].strip())

    parsed_path = urllib.parse.urlparse(url).path
    filename = os.path.basename(urllib.parse.unquote(parsed_path))

    if not filename or "." not in filename:
        content_type = headers.get("Content-Type", "").split(";")[0].strip()
        ext = mimetypes.guess_extension(content_type) or ".bin"
        filename = (filename or f"file_{int(time.time())}") + ext

    filename = re.sub(r'[\\/*?:"<>|]', "_", filename)
    return filename[:180]


def detect_format_info(filename: str, content_type_header: str) -> tuple[str, str]:
    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    guessed_mime, _ = mimetypes.guess_type(filename)
    mime_type = (
        (content_type_header.split(";")[0].strip() if content_type_header else "")
        or guessed_mime
        or "application/octet-stream"
    )
    ext_label = ext.upper() if ext else "UNKNOWN"
    return f"{ext_label} ({mime_type})", ext


def is_hls_url(url: str, content_type: str = "") -> bool:
    parsed_path = urllib.parse.urlparse(url).path.lower()
    ct = content_type.lower()
    return (
        parsed_path.endswith(".m3u8")
        or ".m3u8" in url.lower()
        or "mpegurl" in ct
        or "vnd.apple.mpegurl" in ct
    )


def format_resolution_label(height: int) -> str:
    if height >= 2160:
        return f"4K ({height}p)"
    if height >= 1440:
        return f"2K ({height}p)"
    return f"{height}p"


def extract_telegram_media_details(message: Message) -> tuple[str, str, int, str]:
    media = (
        message.document
        or message.video
        or message.audio
        or message.animation
        or message.voice
        or message.video_note
        or message.sticker
        or message.photo
    )
    if not media:
        raise ValueError("Unsupported or empty media object in message.")

    file_size = getattr(media, "file_size", 0) or 0
    mime_type = getattr(media, "mime_type", "") or ""
    filename = getattr(media, "file_name", None)

    if message.photo and not filename:
        mime_type = "image/jpeg"
        filename = f"photo_{message.id}.jpg"
    elif message.voice and not filename:
        mime_type = mime_type or "audio/ogg"
        filename = f"voice_{message.id}.ogg"
    elif message.video_note and not filename:
        mime_type = mime_type or "video/mp4"
        filename = f"video_note_{message.id}.mp4"
    elif message.sticker and not filename:
        ext = mimetypes.guess_extension(mime_type) or ".webp"
        filename = f"sticker_{message.id}{ext}"
    elif not filename:
        ext = mimetypes.guess_extension(mime_type) or ".bin"
        filename = f"file_{message.id}{ext}"

    filename = re.sub(r'[\\/*?:"<>|]', "_", filename)
    format_label, _ = detect_format_info(filename, mime_type)
    resolved_mime = mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"

    return filename, format_label, file_size, resolved_mime


def encode_file_payload(chat_id: int, message_id: int) -> str:
    raw = f"{chat_id}:{message_id}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")


def decode_file_payload(payload: str) -> tuple[int, int]:
    padding = "=" * (-len(payload) % 4)
    raw = base64.urlsafe_b64decode((payload + padding).encode("utf-8")).decode("utf-8")
    chat_id_str, msg_id_str = raw.split(":")
    return int(chat_id_str), int(msg_id_str)


def build_server_links(bot_username: str, chat_id: int, message_id: int, filename: str) -> tuple[str, str]:
    payload = encode_file_payload(chat_id, message_id)
    tg_file_link = f"https://t.me/{bot_username}?start=f_{payload}"

    base_url = get_base_url()
    safe_url_filename = urllib.parse.quote(filename)
    if base_url:
        direct_dl_link = f"{base_url}/dl/{payload}/{safe_url_filename}"
    else:
        direct_dl_link = tg_file_link

    return direct_dl_link, tg_file_link


async def update_progress_ui(
    status_msg: Message,
    stage: str,
    current: int,
    total: int,
    start_time: float,
    last_edit: dict,
    task_id: str,
    filename: str,
):
    if task_id not in ACTIVE_TASKS:
        raise asyncio.CancelledError("Transfer cancelled by user.")

    now = time.time()
    if (now - last_edit["time"] < 3.5) and (current != total):
        return

    elapsed = max(now - start_time, 0.001)
    speed = current / elapsed
    percentage = (current * 100 / total) if total > 0 else 0
    eta = ((total - current) / speed) if (total > 0 and speed > 0) else 0

    filled = int(min(percentage, 100) // 10)
    bar = "█" * filled + "░" * (10 - filled)

    text = (
        f"**{stage}**\n\n"
        f"📄 **File:** `{filename}`\n"
        f"**[{bar}]** `{percentage:.1f}%`\n"
        f"📦 **Size:** `{human_readable_size(current)} / {human_readable_size(total) if total else 'Unknown'}`\n"
        f"⚡ **Speed:** `{human_readable_size(int(speed))}/s`\n"
        f"⏳ **ETA:** `{format_time(eta)}`"
    )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"🔄 {stage}: {percentage:.1f}% ({human_readable_size(int(speed))}/s)",
                    callback_data="noop",
                )
            ],
            [
                InlineKeyboardButton(
                    "❌ Cancel Transfer", callback_data=f"cancel_{task_id}"
                )
            ],
        ]
    )

    try:
        await status_msg.edit_text(text, reply_markup=keyboard)
        last_edit["time"] = now
    except FloodWait as fw:
        await asyncio.sleep(fw.value)
    except Exception:
        pass


# ==================== YT-DLP HLS FUNCTIONS ====================
def extract_hls_formats(url: str) -> tuple[str, list[dict]]:
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        },
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        title = info.get("title") or "hls_video"
        formats = info.get("formats") or []

        best_by_height = {}
        for f in formats:
            height = f.get("height")
            vcodec = f.get("vcodec")
            if not height or vcodec == "none":
                continue

            tbr = f.get("tbr") or 0
            existing = best_by_height.get(height)
            if not existing or tbr > (existing.get("tbr") or 0):
                best_by_height[height] = {
                    "height": height,
                    "label": format_resolution_label(height),
                    "format_id": f.get("format_id"),
                    "tbr": tbr,
                }

        sorted_qualities = sorted(
            best_by_height.values(),
            key=lambda x: x["height"],
            reverse=True,
        )
        return title, sorted_qualities


def download_hls_with_ytdlp(
    url: str,
    output_template: str,
    task_id: str,
    format_selector: str = "bestvideo+bestaudio/best",
) -> str:
    def progress_hook(d):
        if task_id not in ACTIVE_TASKS:
            raise asyncio.CancelledError("HLS download cancelled by user.")

    ydl_opts = {
        "outtmpl": output_template,
        "format": format_selector,
        "merge_output_format": "mp4",
        "ffmpeg_location": FFMPEG_PATH,
        "concurrent_fragment_downloads": 4,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "progress_hooks": [progress_hook],
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        },
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        downloaded_path = ydl.prepare_filename(info)

        base, _ = os.path.splitext(downloaded_path)
        mp4_path = f"{base}.mp4"
        if os.path.exists(mp4_path):
            return mp4_path
        return downloaded_path


async def upload_and_finalize(
    client: Client,
    status_msg: Message,
    reply_to_chat_id: int,
    reply_to_msg_id: int,
    local_filepath: str,
    filename: str,
    format_label: str,
    ext: str,
    task_id: str,
):
    actual_size = os.path.getsize(local_filepath)
    readable_size = human_readable_size(actual_size)

    if actual_size > 2000 * 1024 * 1024:
        raise ValueError(
            f"File size ({readable_size}) exceeds Telegram's 2 GB limit."
        )

    ul_start = time.time()
    last_edit = {"time": 0.0}

    async def upload_progress(current: int, total: int):
        await update_progress_ui(
            status_msg=status_msg,
            stage="⬆️ Uploading to Telegram",
            current=current,
            total=total,
            start_time=ul_start,
            last_edit=last_edit,
            task_id=task_id,
            filename=filename,
        )

    initial_caption = (
        f"📄 **Title:** `{filename}`\n"
        f"🗂 **Format Type:** `{format_label}`\n"
        f"📦 **File Size:** `{readable_size}`\n"
        f"⏳ **Generating Server Direct Download Link...**"
    )

    sent_msg = None
    try:
        if ext in ("jpg", "jpeg", "png", "webp") and actual_size <= 10 * 1024 * 1024:
            sent_msg = await client.send_photo(
                chat_id=reply_to_chat_id,
                photo=local_filepath,
                caption=initial_caption,
                reply_to_message_id=reply_to_msg_id,
                progress=upload_progress,
            )
        elif ext in ("mp4", "mkv", "mov", "webm"):
            sent_msg = await client.send_video(
                chat_id=reply_to_chat_id,
                video=local_filepath,
                caption=initial_caption,
                file_name=filename,
                supports_streaming=True,
                reply_to_message_id=reply_to_msg_id,
                progress=upload_progress,
            )
        elif ext in ("mp3", "m4a", "flac", "wav", "ogg", "aac"):
            sent_msg = await client.send_audio(
                chat_id=reply_to_chat_id,
                audio=local_filepath,
                caption=initial_caption,
                file_name=filename,
                reply_to_message_id=reply_to_msg_id,
                progress=upload_progress,
            )
        else:
            sent_msg = await client.send_document(
                chat_id=reply_to_chat_id,
                document=local_filepath,
                caption=initial_caption,
                file_name=filename,
                force_document=True,
                reply_to_message_id=reply_to_msg_id,
                progress=upload_progress,
            )
    except RPCError:
        sent_msg = await client.send_document(
            chat_id=reply_to_chat_id,
            document=local_filepath,
            caption=initial_caption,
            file_name=filename,
            force_document=True,
            reply_to_message_id=reply_to_msg_id,
            progress=upload_progress,
        )

    bot_me = await client.get_me()
    direct_dl_link, tg_file_link = build_server_links(
        bot_username=bot_me.username,
        chat_id=sent_msg.chat.id,
        message_id=sent_msg.id,
        filename=filename,
    )

    final_caption = (
        f"📄 **Title:** `{filename}`\n"
        f"🗂 **Format Type:** `{format_label}`\n"
        f"📦 **File Size:** `{readable_size}`\n"
        f"🌐 **Direct Download Link:** [Download File]({direct_dl_link})\n"
        f"✈️ **Telegram File Link:** [Get File in Telegram]({tg_file_link})"
    )

    buttons = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🌐 Direct Download Link", url=direct_dl_link),
                InlineKeyboardButton("✈️ Telegram File Link", url=tg_file_link),
            ]
        ]
    )

    await sent_msg.edit_caption(final_caption, reply_markup=buttons)
    await status_msg.delete()


async def process_hls_selection(
    client: Client,
    status_msg: Message,
    session: dict,
    selected_key: str,
):
    url = session["url"]
    chat_id = session["chat_id"]
    orig_msg_id = session["msg_id"]
    qualities = session["qualities"]

    if selected_key == "best":
        format_selector = "bestvideo+bestaudio/best"
        quality_label = "Best Available"
    else:
        q_info = qualities.get(selected_key)
        if not q_info:
            try:
                await status_msg.edit_text("⚠️ **Selected quality not found.** Please send the link again.")
            except Exception:
                pass
            return
        height = q_info["height"]
        quality_label = q_info["label"]
        fmt_id = q_info.get("format_id")
        if fmt_id:
            format_selector = f"{fmt_id}+bestaudio/{fmt_id}/bestvideo[height<={height}]+bestaudio/best[height<={height}]/best"
        else:
            format_selector = f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best"

    task_id = f"{chat_id}_{orig_msg_id}"
    ACTIVE_TASKS.add(task_id)
    local_filepath = None

    try:
        await status_msg.edit_text(
            f"🎬 **Downloading HLS Stream ({quality_label})...**\n\n"
            f"Merging video & audio segments into **MP4** using `yt-dlp` + `ffmpeg`...\n"
            f"*(This may take a minute depending on video length)*",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Cancel Transfer", callback_data=f"cancel_{task_id}")]]
            ),
        )

        output_template = os.path.join(DOWNLOAD_DIR, f"{task_id}_%(title)s.%(ext)s")
        local_filepath = await loop.run_in_executor(
            None, download_hls_with_ytdlp, url, output_template, task_id, format_selector
        )
        filename = os.path.basename(local_filepath).replace(f"{task_id}_", "", 1)
        if not filename.lower().endswith(".mp4"):
            filename = f"{os.path.splitext(filename)[0]}.mp4"
        format_label, ext = detect_format_info(filename, "video/mp4")

        await upload_and_finalize(
            client=client,
            status_msg=status_msg,
            reply_to_chat_id=chat_id,
            reply_to_msg_id=orig_msg_id,
            local_filepath=local_filepath,
            filename=filename,
            format_label=f"{format_label} [{quality_label}]",
            ext=ext,
            task_id=task_id,
        )

    except Exception as e:
        logger.exception("Error processing HLS selection")
        err_text = (
            f"❌ **HLS Download / Upload Error**\n\n"
            f"🔸 **Quality:** `{quality_label}`\n"
            f"🔸 **Error Type:** `{type(e).__name__}`\n"
            f"🔸 **Error Details:** `{str(e)}`"
        )
        try:
            await status_msg.edit_text(err_text, disable_web_page_preview=True)
        except Exception:
            await client.send_message(chat_id, err_text, disable_web_page_preview=True)
    finally:
        ACTIVE_TASKS.discard(task_id)
        if local_filepath and os.path.exists(local_filepath):
            os.remove(local_filepath)


# ==================== BOT HANDLERS ====================
@app.on_message(filters.command("start"))
async def start_handler(client: Client, message: Message):
    try:
        if len(message.command) > 1 and message.command[1].startswith("f_"):
            payload = message.command[1][2:]
            try:
                origin_chat_id, origin_msg_id = decode_file_payload(payload)
                await client.copy_message(
                    chat_id=message.chat.id,
                    from_chat_id=origin_chat_id,
                    message_id=origin_msg_id,
                )
                return
            except Exception as e:
                await message.reply_text(
                    f"❌ **Failed to retrieve Telegram file link.**\n"
                    f"**Error Type:** `{type(e).__name__}`\n"
                    f"**Details:** `{str(e)}`"
                )
                return

        await message.reply_text(
            "👋 **Welcome to the File & Direct Link Uploader Bot!**\n\n"
            "**How to use me:**\n"
            "1️⃣ **Send a Direct Download Link** (`http://` or `https://`) — I will download and upload it to Telegram with live progress and generate your Server Direct Download Link.\n"
            "2️⃣ **Send a `.m3u8` HLS Video Stream** — If multiple qualities (4K, 2K, 1080p, 720p, 480p, 360p, etc.) exist, I will show **quality choice buttons** so you can pick your preferred resolution!\n"
            "3️⃣ **Upload any Local File** — I will generate its **Server Direct Download Link**, **Telegram File Link**, **Format Type**, and **File Size**!"
        )
    except Exception as e:
        await message.reply_text(
            f"⚠️ **Error in /start handler**\n"
            f"**Error Type:** `{type(e).__name__}`\n"
            f"**Message:** `{str(e)}`"
        )


# SINGLE UNFILTERED CALLBACK HANDLER (prevents regex filter drops)
@app.on_callback_query()
async def universal_callback_handler(client: Client, query: CallbackQuery):
    raw_data = query.data
    data = (
        raw_data.decode("utf-8", errors="ignore")
        if isinstance(raw_data, bytes)
        else str(raw_data or "")
    )
    logger.info(
        "Callback clicked: data=%s user=%s",
        data,
        getattr(query.from_user, "id", None),
    )

    if data == "noop":
        try:
            await query.answer("Processing...", show_alert=False)
        except Exception:
            pass
        return

    if data.startswith("cancel_"):
        try:
            await query.answer("Cancelling...", show_alert=False)
        except Exception:
            pass

        task_id = data.split("_", 1)[1]
        if task_id in ACTIVE_TASKS:
            ACTIVE_TASKS.discard(task_id)
        elif task_id in PENDING_HLS:
            session = PENDING_HLS.pop(task_id, None)
            target_msg = query.message or (session.get("status_msg") if session else None)
            if target_msg:
                try:
                    await target_msg.edit_text("❌ **Quality selection cancelled.**")
                except Exception:
                    pass
        return

    if data.startswith("hlsq_"):
        try:
            await query.answer("Starting download...", show_alert=False)
        except Exception as e:
            logger.warning("query.answer failed: %s", e)

        parts = data.split("_", 2)
        if len(parts) != 3:
            return

        _, session_id, selected_key = parts
        session = PENDING_HLS.pop(session_id, None)
        if not session:
            if query.message:
                try:
                    await query.message.edit_text(
                        "⚠️ **This quality menu expired (bot may have restarted).**\n"
                        "Please send the `.m3u8` link again."
                    )
                except Exception:
                    pass
            return

        status_msg = query.message or session["status_msg"]
        # Launch in background so the callback dispatcher worker returns immediately
        asyncio.create_task(
            process_hls_selection(client, status_msg, session, selected_key)
        )
        return

    # Catch-all acknowledge so any unknown button stops spinning
    try:
        await query.answer()
    except Exception:
        pass


# ==================== HANDLER 1: LOCAL FILES UPLOADED TO BOT ====================
MEDIA_FILTER = (
    filters.document
    | filters.video
    | filters.audio
    | filters.photo
    | filters.animation
    | filters.voice
    | filters.video_note
    | filters.sticker
)


@app.on_message(MEDIA_FILTER)
async def local_file_handler(client: Client, message: Message):
    status_msg = None
    try:
        status_msg = await message.reply_text(
            "⚙️ **Processing your local file and generating links...**",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔄 Processing Local File...", callback_data="noop")]]
            ),
            quote=True,
        )
    except Exception as e:
        await message.reply_text(
            f"❌ **Message Error (Failed to send status message)**\n"
            f"🔸 **Error Type:** `{type(e).__name__}`\n"
            f"🔸 **Error Details:** `{str(e)}`"
        )
        return

    try:
        filename, format_label, file_size, _ = extract_telegram_media_details(message)
        readable_size = human_readable_size(file_size)

        sent_msg = await message.copy(
            chat_id=message.chat.id,
            reply_to_message_id=message.id,
        )

        bot_me = await client.get_me()
        direct_dl_link, tg_file_link = build_server_links(
            bot_username=bot_me.username,
            chat_id=sent_msg.chat.id,
            message_id=sent_msg.id,
            filename=filename,
        )

        final_caption = (
            f"📄 **Title:** `{filename}`\n"
            f"🗂 **Format Type:** `{format_label}`\n"
            f"📦 **File Size:** `{readable_size}`\n"
            f"🌐 **Direct Download Link:** [Download File]({direct_dl_link})\n"
            f"✈️ **Telegram File Link:** [Get File in Telegram]({tg_file_link})"
        )

        buttons = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🌐 Direct Download Link", url=direct_dl_link),
                    InlineKeyboardButton("✈️ Telegram File Link", url=tg_file_link),
                ]
            ]
        )

        await sent_msg.edit_caption(final_caption, reply_markup=buttons)
        await status_msg.delete()

    except Exception as e:
        err_text = (
            f"❌ **Local File Processing Error**\n\n"
            f"🔸 **Error Type:** `{type(e).__name__}`\n"
            f"🔸 **Error Details:** `{str(e)}`"
        )
        try:
            await status_msg.edit_text(err_text)
        except Exception as msg_err:
            await message.reply_text(
                f"{err_text}\n🔸 **Secondary Message Error:** `{type(msg_err).__name__}: {msg_err}`"
            )


# ==================== HANDLER 2: DIRECT DOWNLOADABLE URLS & HLS (.m3u8) ====================
async def handle_hls_link_with_quality_menu(status_msg: Message, message: Message, url: str):
    await status_msg.edit_text("🔍 **Inspecting available video qualities in `.m3u8` stream...**")
    title, qualities = await loop.run_in_executor(None, extract_hls_formats, url)

    if len(qualities) > 1:
        session_id = uuid.uuid4().hex[:8]
        q_map = {}
        rows = []
        current_row = []

        for q in qualities:
            key = str(q["height"])
            q_map[key] = q
            current_row.append(
                InlineKeyboardButton(
                    f"🎬 {q['label']}",
                    callback_data=f"hlsq_{session_id}_{key}",
                )
            )
            if len(current_row) == 2:
                rows.append(current_row)
                current_row = []

        if current_row:
            rows.append(current_row)

        rows.append(
            [InlineKeyboardButton("⚡ Best Available Quality", callback_data=f"hlsq_{session_id}_best")]
        )
        rows.append(
            [InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{session_id}")]
        )

        PENDING_HLS[session_id] = {
            "url": url,
            "chat_id": message.chat.id,
            "msg_id": message.id,
            "status_msg": status_msg,
            "qualities": q_map,
        }

        await status_msg.edit_text(
            f"🎬 **Multiple Qualities Found!**\n\n"
            f"📄 **Stream:** `{title}`\n"
            f"Choose the video quality you want to download and upload:",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return True

    return False


@app.on_message(filters.text & filters.regex(r"https?://[^\s]+"))
async def url_upload_handler(client: Client, message: Message):
    url_match = re.search(r"https?://[^\s]+", message.text)
    if not url_match:
        return

    url = url_match.group(0)
    task_id = f"{message.chat.id}_{message.id}"
    local_filepath = None
    status_msg = None

    try:
        status_msg = await message.reply_text(
            "🔍 **Connecting to URL and inspecting headers...**",
            quote=True,
        )
    except Exception as e:
        await message.reply_text(
            f"❌ **Message Error (Failed to initialize status message)**\n"
            f"**Error Type:** `{type(e).__name__}`\n"
            f"**Details:** `{str(e)}`"
        )
        return

    try:
        if is_hls_url(url):
            showed_menu = await handle_hls_link_with_quality_menu(status_msg, message, url)
            if showed_menu:
                return

            ACTIVE_TASKS.add(task_id)
            await status_msg.edit_text(
                "🎬 **HLS Stream (`.m3u8`) detected!**\n\n"
                "Downloading video segments and merging into **MP4**...",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("❌ Cancel Transfer", callback_data=f"cancel_{task_id}")]]
                ),
            )
            output_template = os.path.join(DOWNLOAD_DIR, f"{task_id}_%(title)s.%(ext)s")
            local_filepath = await loop.run_in_executor(
                None, download_hls_with_ytdlp, url, output_template, task_id
            )
            filename = os.path.basename(local_filepath).replace(f"{task_id}_", "", 1)
            if not filename.lower().endswith(".mp4"):
                filename = f"{os.path.splitext(filename)[0]}.mp4"
            format_label, ext = detect_format_info(filename, "video/mp4")

        else:
            ACTIVE_TASKS.add(task_id)
            timeout = ClientTimeout(total=3600, connect=30)
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                )
            }
            async with ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(url, allow_redirects=True) as response:
                    if response.status >= 400:
                        raise RuntimeError(f"HTTP {response.status} - {response.reason}")

                    content_type = response.headers.get("Content-Type", "")
                    if is_hls_url(str(response.url), content_type):
                        ACTIVE_TASKS.discard(task_id)
                        showed_menu = await handle_hls_link_with_quality_menu(
                            status_msg, message, str(response.url)
                        )
                        if showed_menu:
                            return

                        ACTIVE_TASKS.add(task_id)
                        output_template = os.path.join(DOWNLOAD_DIR, f"{task_id}_%(title)s.%(ext)s")
                        local_filepath = await loop.run_in_executor(
                            None, download_hls_with_ytdlp, str(response.url), output_template, task_id
                        )
                        filename = os.path.basename(local_filepath).replace(f"{task_id}_", "", 1)
                        format_label, ext = detect_format_info(filename, "video/mp4")
                    else:
                        filename = extract_filename(str(response.url), response.headers)
                        format_label, ext = detect_format_info(filename, content_type)
                        total_size = int(response.headers.get("Content-Length", 0))

                        if total_size > 2000 * 1024 * 1024:
                            raise ValueError(
                                f"File size ({human_readable_size(total_size)}) exceeds Telegram's 2 GB limit."
                            )

                        local_filepath = os.path.join(DOWNLOAD_DIR, f"{task_id}_{filename}")
                        downloaded = 0
                        dl_start = time.time()
                        last_edit = {"time": 0.0}

                        with open(local_filepath, "wb") as f:
                            async for chunk in response.content.iter_chunked(512 * 1024):
                                if task_id not in ACTIVE_TASKS:
                                    raise asyncio.CancelledError("Download cancelled by user.")
                                f.write(chunk)
                                downloaded += len(chunk)
                                await update_progress_ui(
                                    status_msg=status_msg,
                                    stage="⬇️ Downloading from Link",
                                    current=downloaded,
                                    total=total_size,
                                    start_time=dl_start,
                                    last_edit=last_edit,
                                    task_id=task_id,
                                    filename=filename,
                                )

        await upload_and_finalize(
            client=client,
            status_msg=status_msg,
            reply_to_chat_id=message.chat.id,
            reply_to_msg_id=message.id,
            local_filepath=local_filepath,
            filename=filename,
            format_label=format_label,
            ext=ext,
            task_id=task_id,
        )

    except Exception as e:
        logger.exception("Error in url_upload_handler")
        err_text = (
            f"❌ **Download / Upload Error**\n\n"
            f"🔸 **Error Type:** `{type(e).__name__}`\n"
            f"🔸 **Error Details:** `{str(e)}`\n"
            f"🔗 **Source Link:** {url}"
        )
        try:
            await status_msg.edit_text(err_text, disable_web_page_preview=True)
        except Exception as msg_err:
            await message.reply_text(
                f"{err_text}\n🔸 **Secondary Message Error:** `{type(msg_err).__name__}: {msg_err}`",
                disable_web_page_preview=True,
            )
    finally:
        ACTIVE_TASKS.discard(task_id)
        if local_filepath and os.path.exists(local_filepath):
            os.remove(local_filepath)


# ==================== RENDER WEB SERVER & DIRECT STREAMING ====================
async def health_check(request: web.Request):
    global DETECTED_BASE_URL
    host = request.headers.get("Host", "")
    if host and not host.startswith(("127.0.0.1", "localhost", "0.0.0.0")):
        proto = request.headers.get("X-Forwarded-Proto", "https")
        DETECTED_BASE_URL = f"{proto}://{host}"
    return web.Response(text="Telegram File & URL Uploader Bot is running!", status=200)


async def stream_telegram_file(request: web.Request):
    payload = request.match_info.get("payload", "")
    try:
        chat_id, msg_id = decode_file_payload(payload)
        msg = await app.get_messages(chat_id, msg_id)
        if not msg or not msg.media:
            return web.Response(text="404: File not found on Telegram.", status=404)

        filename, _, file_size, mime_type = extract_telegram_media_details(msg)

        headers = {
            "Content-Type": mime_type,
            "Content-Disposition": f'attachment; filename="{filename}"',
        }
        if file_size > 0:
            headers["Content-Length"] = str(file_size)

        response = web.StreamResponse(status=200, reason="OK", headers=headers)
        await response.prepare(request)

        async for chunk in app.stream_media(msg):
            await response.write(chunk)

        await response.write_eof()
        return response

    except Exception as e:
        return web.Response(
            text=f"Download Error ({type(e).__name__}): {str(e)}",
            status=500,
        )


async def main():
    if not API_ID or not API_HASH or not BOT_TOKEN:
        raise ValueError(
            "Missing API_ID, API_HASH, or BOT_TOKEN in Render Environment Variables."
        )

    server = web.Application()
    server.router.add_get("/", health_check)
    server.router.add_get("/dl/{payload}/{filename}", stream_telegram_file)

    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Web & Direct-Stream server listening on port %s", PORT)

    await app.start()
    me = await app.get_me()
    logger.info("Bot @%s started successfully!", me.username)
    await idle()
    await app.stop()


if __name__ == "__main__":
    loop.run_until_complete(main())
