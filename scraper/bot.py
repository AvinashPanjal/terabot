import asyncio
import os
import re
import httpx
import json
import time
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from telegram.request import HTTPXRequest
from dotenv import load_dotenv
from urllib.parse import quote

# Monkeypatch socket to force IPv4 DNS resolution (prevents container IPv6 connection timeouts)
import socket
orig_getaddrinfo = socket.getaddrinfo
def patched_getaddrinfo(*args, **kwargs):
    args_list = list(args)
    if len(args_list) >= 3:
        args_list[2] = socket.AF_INET
    else:
        kwargs['family'] = socket.AF_INET
    return orig_getaddrinfo(*args_list, **kwargs)
socket.getaddrinfo = patched_getaddrinfo

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_ADMIN_ID = os.getenv("TELEGRAM_ADMIN_ID")
PORT = os.getenv("PORT", "8000")
API_ENDPOINT = f"http://127.0.0.1:{PORT}/api/extract"
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL") or f"http://localhost:{PORT}"
# Set 2GB limit if Local Telegram Bot API Server is configured, otherwise 50MB limit for official Bot API
MAX_FILE_SIZE = 2000000000 if os.getenv("TELEGRAM_LOCAL_API_URL") else 50000000
COOKIE_STORE_PATH = os.getenv(
    "TERABOX_COOKIE_STORE",
    os.path.join(os.path.dirname(__file__), "cookie_store.json")
)

# Enforce a 3-minute video duration limit (180 seconds) to ensure lightning-fast downloads
# and guarantee files fit under Telegram's 50MB bot upload limit.
TRIM_DURATION = 180 

# Regex to find Terabox domains
TERABOX_REGEX = r"https?:\/\/(www\.)?(terabox\.com|terabox\.app|teraboxapp\.com|1024tera\.com|nephobox\.com|4funbox\.com|mirrobox\.com|momerybox\.com|teraboxlink\.com|terafileshare\.com|terasharelink\.com|terasharefile\.com|terashare\.link|freeterabox\.com)[^\s]+"

def normalize_ndus(ndus: str | None) -> str | None:
    if not ndus:
        return None
    value = ndus.strip().strip('"').strip("'")
    match = re.search(r"(?:^|;\s*)ndus=([^;]+)", value)
    if match:
        value = match.group(1).strip()
    return value or None

def is_admin(update: Update) -> bool:
    if not TELEGRAM_ADMIN_ID or not update.effective_user:
        return False
    admin_id = str(TELEGRAM_ADMIN_ID).strip().strip('"').strip("'")
    return str(update.effective_user.id) == admin_id

def mask_cookie(ndus: str) -> str:
    if len(ndus) <= 12:
        return "***"
    return f"{ndus[:6]}...{ndus[-4:]}"

def load_saved_cookie() -> str | None:
    try:
        if not os.path.exists(COOKIE_STORE_PATH):
            return None
        with open(COOKIE_STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return normalize_ndus(data.get("ndus"))
    except Exception as e:
        print(f"Failed to read cookie store: {e}")
        return None

def save_cookie(ndus: str, updated_by: int | None = None):
    os.makedirs(os.path.dirname(COOKIE_STORE_PATH), exist_ok=True)
    temp_path = f"{COOKIE_STORE_PATH}.tmp"
    payload = {
        "ndus": ndus,
        "updated_at": int(time.time()),
        "updated_by": updated_by,
    }
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(temp_path, COOKIE_STORE_PATH)

async def check_cookie_valid(ndus: str) -> bool:
    ndus = normalize_ndus(ndus)
    if not ndus:
        return False
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
        "Cookie": f"ndus={ndus}",
        "Referer": "https://www.terabox.app/"
    }
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            for check_url in ("https://www.terabox.app/main", "https://www.1024tera.com/main"):
                res = await client.get(check_url, headers=headers)
                final_url = str(res.url).lower()
                if res.status_code == 200 and "login" not in final_url and "passport" not in final_url:
                    return True
                print(f"Cookie validation failed for {check_url}: status={res.status_code}, final_url={final_url}")
    except Exception as e:
        print(f"Cookie validation failed with exception: {e}")
    return False

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Welcome to TeraFetch Bot!\n\n"
        "Send me a TeraBox link (or any of its mirror domains like terasharefile, freeterabox, etc.), and I'll extract, download, and send the video directly into this chat for you.\n\n"
        "⚡ **Fast & Unlimited (Full Video downloading enabled!)**",
        parse_mode="Markdown"
    )

async def setcookie(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    print(f"Received /setcookie request from user {update.effective_user.id if update.effective_user else None} with args={context.args}")
    if not TELEGRAM_ADMIN_ID:
        await update.message.reply_text("Cookie updates are disabled. Set TELEGRAM_ADMIN_ID first.")
        return
    if not is_admin(update):
        print(f"Setcookie validation failed: Admin ID is '{TELEGRAM_ADMIN_ID}', user ID is '{update.effective_user.id if update.effective_user else None}'")
        await update.message.reply_text("You are not allowed to update the TeraBox cookie.")
        return

    args = list(context.args)
    force = False
    if args and args[0].lower() == "force":
        force = True
        args = args[1:]

    raw_cookie = " ".join(args).strip()
    ndus = normalize_ndus(raw_cookie)
    if not ndus:
        await update.message.reply_text(
            "Send the command like this:\n"
            "/setcookie ndus=YOUR_COOKIE_VALUE\n\n"
            "If verification is failing but you want to force save it:\n"
            "/setcookie force ndus=YOUR_COOKIE_VALUE"
        )
        return

    if not force:
        status_msg = await update.message.reply_text("Checking the cookie with TeraBox...")
        if not await check_cookie_valid(ndus):
            await status_msg.edit_text(
                "❌ That cookie did not validate.\n\n"
                "If you are sure this cookie is correct and want to bypass this check, send:\n"
                f"`/setcookie force ndus={ndus}`",
                parse_mode="Markdown"
            )
            return
    else:
        status_msg = await update.message.reply_text("Saving cookie (forced verification bypass)...")

    save_cookie(ndus, updated_by=update.effective_user.id if update.effective_user else None)
    await status_msg.edit_text(
        f"Saved new TeraBox cookie: {mask_cookie(ndus)}\n"
        "The extractor will use it on the next download request."
    )

async def cookie_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    if not is_admin(update):
        await update.message.reply_text("You are not allowed to view cookie status.")
        return

    ndus = load_saved_cookie()
    if not ndus:
        await update.message.reply_text("No saved TeraBox cookie found yet.")
        return

    is_valid = await check_cookie_valid(ndus)
    status = "valid" if is_valid else "expired or rejected"
    await update.message.reply_text(f"Saved cookie {mask_cookie(ndus)} is {status}.")

async def get_video_metadata(filepath: str) -> tuple[int, int, int]:
    """Extract (width, height, duration) using ffprobe."""
    import shutil
    ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
    try:
        cmd = [
            ffprobe_bin, '-v', 'error',
            '-select_streams', 'v:0',
            '-show_entries', 'stream=width,height,duration',
            '-show_entries', 'format=duration',
            '-of', 'json',
            filepath
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=os.environ
        )
        stdout, _ = await proc.communicate()
        data = json.loads(stdout.decode('utf-8', errors='ignore'))
        
        streams = data.get("streams", [])
        fmt = data.get("format", {})
        
        width = 0
        height = 0
        duration = 0
        
        if streams:
            width = int(streams[0].get("width") or 0)
            height = int(streams[0].get("height") or 0)
            dur_str = streams[0].get("duration")
            if dur_str:
                duration = int(float(dur_str))
                
        if duration == 0 and "duration" in fmt:
            dur_str = fmt.get("duration")
            if dur_str:
                duration = int(float(dur_str))
                
        print(f"[Bot] Probed video metadata: {width}x{height}, duration={duration}s")
        return width, height, duration
    except Exception as e:
        print(f"[Bot] Error probing video metadata for {filepath}: {e}")
        return 0, 0, 0

async def download_and_send_video(
    direct_url: str,
    filename: str,
    cookies: str,
    chat_id: int,
    bot,
    status_msg=None,
    file_index=None,
    total_files=None
) -> bool:
    import uuid
    import tempfile
    task_id = str(uuid.uuid4())[:8]
    temp_dir = tempfile.gettempdir()
    temp_filename = os.path.join(temp_dir, f"video_{chat_id}_{task_id}.mp4")
    faststart_filepath = os.path.join(temp_dir, f"video_{chat_id}_{task_id}_stream.mp4")
    thumb_filepath = os.path.join(temp_dir, f"video_{chat_id}_{task_id}_thumb.jpg")
    prefix = f"[{file_index}/{total_files}] " if (file_index and total_files) else ""
    
    try:
        if status_msg is None:
            status_msg = await bot.send_message(chat_id=chat_id, text=f"⏳ {prefix}Downloading video...")
        else:
            await status_msg.edit_text(f"⏳ {prefix}Downloading video... (Speed Boost Active)")

        cmd = [
            'yt-dlp', direct_url,
            '--add-header', 'Referer: https://www.terabox.app/',
        ]
        if cookies:
            cmd += ['--add-header', f'Cookie: {cookies}']
        
        cmd += [
            '--concurrent-fragments', '8',
            '--no-playlist',
            '--no-warnings',
            '--retries', '3',
            '--fragment-retries', '5',
            '-o', temp_filename
        ]
        
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=1800.0)
            if process.returncode != 0:
                error_msg = stderr.decode() if stderr else "Unknown error"
                await status_msg.edit_text(f"❌ {prefix}Failed to download:\n`{error_msg[-300:]}`", parse_mode="Markdown")
                return False
        except asyncio.TimeoutError:
            try:
                process.kill()
            except Exception:
                pass
            await status_msg.edit_text(f"❌ {prefix}Download timed out.")
            return False
            
        actual_filepath = temp_filename
        if not os.path.exists(actual_filepath) and os.path.exists(temp_filename + ".mp4"):
            actual_filepath = temp_filename + ".mp4"

        if not os.path.exists(actual_filepath) or os.path.getsize(actual_filepath) == 0:
            await status_msg.edit_text(f"❌ {prefix}Downloaded file was empty or not found.")
            return False

        # Apply FastStart remux to guarantee native streaming compatibility on Telegram mobile & desktop
        final_upload_path = actual_filepath
        import shutil
        ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
        try:
            print(f"[Bot] Running FastStart remux with {ffmpeg_bin} on {actual_filepath}...")
            remux_cmd = [
                ffmpeg_bin, '-y', '-i', actual_filepath,
                '-c', 'copy',
                '-movflags', '+faststart',
                faststart_filepath
            ]
            remux_proc = await asyncio.create_subprocess_exec(
                *remux_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=os.environ
            )
            await asyncio.wait_for(remux_proc.communicate(), timeout=60.0)
            if remux_proc.returncode == 0 and os.path.exists(faststart_filepath) and os.path.getsize(faststart_filepath) > 0:
                final_upload_path = faststart_filepath
                print(f"[Bot] FastStart remux successful: {os.path.getsize(faststart_filepath)} bytes")
            else:
                print(f"[Bot] FastStart copy remux exited with code {remux_proc.returncode}, attempting transcode fallback...")
                transcode_cmd = [
                    ffmpeg_bin, '-y', '-i', actual_filepath,
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '24',
                    '-c:a', 'aac', '-b:a', '128k',
                    '-movflags', '+faststart',
                    faststart_filepath
                ]
                trans_proc = await asyncio.create_subprocess_exec(
                    *transcode_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=os.environ
                )
                await asyncio.wait_for(trans_proc.communicate(), timeout=180.0)
                if trans_proc.returncode == 0 and os.path.exists(faststart_filepath) and os.path.getsize(faststart_filepath) > 0:
                    final_upload_path = faststart_filepath
                    print(f"[Bot] FastStart transcode successful: {os.path.getsize(faststart_filepath)} bytes")
        except Exception as remux_err:
            print(f"[Bot] FastStart remux warning: {remux_err}. Using original file.")

        # Probe video dimensions and duration for native Telegram in-app player rendering
        width, height, duration = await get_video_metadata(final_upload_path)

        # Generate a video thumbnail frame
        has_thumb = False
        try:
            seek_time = "00:00:01" if duration > 1 else "00:00:00"
            thumb_cmd = [
                ffmpeg_bin, '-y', '-ss', seek_time, '-i', final_upload_path,
                '-vframes', '1',
                '-vf', 'scale=320:-1',
                thumb_filepath
            ]
            thumb_proc = await asyncio.create_subprocess_exec(
                *thumb_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=os.environ
            )
            await asyncio.wait_for(thumb_proc.communicate(), timeout=15.0)
            has_thumb = os.path.exists(thumb_filepath) and os.path.getsize(thumb_filepath) > 0
            if has_thumb:
                print(f"[Bot] Thumbnail generated: {os.path.getsize(thumb_filepath)} bytes")
        except Exception as thumb_err:
            print(f"[Bot] Thumbnail generation warning: {thumb_err}")

        local_api_url = os.getenv("TELEGRAM_LOCAL_API_URL")
        max_size_allowed = 2000000000 if local_api_url else 50000000
            
        file_size = os.path.getsize(final_upload_path)
        if file_size > max_size_allowed:
            encoded_filename = quote(filename)
            encoded_url = quote(direct_url)
            encoded_cookies = quote(cookies)
            player_link = f"{PUBLIC_URL}/player?url={encoded_url}&cookies={encoded_cookies}&filename={encoded_filename}"
            download_link = f"{PUBLIC_URL}/api/download?url={encoded_url}&cookies={encoded_cookies}&filename={encoded_filename}"
            limit_mb = max_size_allowed / 1000000
            await status_msg.edit_text(
                f"⚠️ **{prefix}File size ({file_size/1000000:.1f} MB) exceeds Telegram bot upload limits ({limit_mb:.0f} MB)**\n\n"
                f"👉 You can watch or download it directly in your browser:\n"
                f"🎥 [Stream & Watch Video]({player_link})\n"
                f"📥 [Direct Download]({download_link})",
                parse_mode="Markdown"
            )
            return False
        
        await status_msg.edit_text(f"🚀 {prefix}Uploading to Telegram...")

        abs_filepath = os.path.abspath(final_upload_path)
        
        upload_kwargs = {
            "chat_id": chat_id,
            "supports_streaming": True,
            "write_timeout": 300,
            "read_timeout": 300
        }
        if duration > 0:
            upload_kwargs["duration"] = duration
        if width > 0 and height > 0:
            upload_kwargs["width"] = width
            upload_kwargs["height"] = height

        print(f"[Bot] Uploading {final_upload_path} ({file_size} bytes, streamable=True, dur={duration}s, {width}x{height}) to chat {chat_id}...")

        if local_api_url:
            try:
                thumb_file = open(thumb_filepath, "rb") if has_thumb else None
                try:
                    await bot.send_video(
                        video=abs_filepath,
                        thumbnail=thumb_file,
                        **upload_kwargs
                    )
                finally:
                    if thumb_file:
                        thumb_file.close()
            except Exception as local_err:
                print(f"Local file sending failed: {local_err}. Trying direct upload...")
                with open(final_upload_path, "rb") as video_file:
                    thumb_file = open(thumb_filepath, "rb") if has_thumb else None
                    try:
                        await bot.send_video(
                            video=video_file,
                            thumbnail=thumb_file,
                            **upload_kwargs
                        )
                    finally:
                        if thumb_file:
                            thumb_file.close()
        else:
            with open(final_upload_path, "rb") as video_file:
                thumb_file = open(thumb_filepath, "rb") if has_thumb else None
                try:
                    await bot.send_video(
                        video=video_file,
                        thumbnail=thumb_file,
                        **upload_kwargs
                    )
                finally:
                    if thumb_file:
                        thumb_file.close()
        
        print(f"[Bot] Successfully delivered video to Telegram chat {chat_id}!")
        
        try:
            await status_msg.delete()
        except Exception:
            pass
        return True

    except Exception as e:
        print(f"Error in download_and_send_video: {e}")
        try:
            if status_msg:
                await status_msg.edit_text(f"❌ {prefix}Upload error: {str(e)}")
        except Exception:
            pass
        return False
    finally:
        for f in [
            temp_filename,
            temp_filename + ".mp4",
            faststart_filepath,
            thumb_filepath,
            actual_filepath + ".stream.mp4",
            actual_filepath + ".thumb.jpg"
        ]:
            if os.path.exists(f):
                try:
                    os.remove(f)
                except Exception:
                    pass

async def process_single_url(url: str, chat_id: int, bot, url_index=None, total_urls=None) -> bool:
    prefix = f"[{url_index}/{total_urls}] " if (url_index and total_urls) else ""
    try:
        status_msg = await bot.send_message(chat_id=chat_id, text=f"🔍 {prefix}Extracting link: {url}\nThis might take up to 20 seconds...")
    except Exception as e:
        print(f"Failed to send initial status message for {url}: {e}")
        return False
    
    try:
        async with httpx.AsyncClient(timeout=180.0, follow_redirects=True) as client:
            payload = {"url": url}
            res = await client.post(API_ENDPOINT, json=payload)
            
            if res.status_code != 200:
                try:
                    error_detail = res.json().get("detail", "Unknown error")
                except Exception:
                    error_detail = res.text
                await status_msg.edit_text(f"❌ {prefix}Failed to extract: {error_detail}")
                return False
            
            data = res.json()
            cookies = data.get("cookies", "")
            file_list = data.get("fileList") or []
            is_folder = data.get("isFolder", False) or len(file_list) > 1

            if len(file_list) > 1:
                surl = data.get("surl", "")
                surl_clean = surl.lstrip("1") if surl else ""

                # Format a rich verification list with all individual video links
                lines = [
                    f"🎬 **Multiple Videos Detected ({len(file_list)} Videos Found)**\n",
                    "Here are the individual links for each video so you can stream, download, or verify them:\n\n"
                ]

                for idx, item in enumerate(file_list):
                    item_name = item.get("filename") or f"video_{idx+1}.mp4"
                    item_url = item.get("directUrl")
                    fs_id = item.get("fs_id")
                    size_bytes = item.get("size")
                    size_str = ""
                    if size_bytes:
                        try:
                            mb = float(size_bytes) / (1024 * 1024)
                            size_str = f" `({mb:.1f} MB)`" if mb >= 1 else f" `({float(size_bytes)/1024:.0f} KB)`"
                        except Exception:
                            pass
                    
                    single_tera_link = item.get("singleLink") or (f"https://1024terabox.com/s/1{surl_clean}?fid={fs_id}" if (surl_clean and fs_id) else "")
                    stream_link = f"{PUBLIC_URL}/api/stream?url={quote(item_url)}&cookies={quote(cookies)}" if item_url else ""
                    
                    entry = f"**{idx+1}. {item_name}**{size_str}\n"
                    if stream_link:
                        entry += f"▶️ [Direct Stream / Download]({stream_link})\n"
                    if single_tera_link:
                        entry += f"🔗 Single Link: `{single_tera_link}`\n"
                    entry += "\n"
                    lines.append(entry)

                full_links_text = "".join(lines)

                # Send the individual links message (chunked if > 3800 chars)
                # This message stays in chat permanently so the user can verify each individual link
                max_chunk = 3800
                for c_start in range(0, len(full_links_text), max_chunk):
                    chunk_text = full_links_text[c_start:c_start + max_chunk]
                    try:
                        await bot.send_message(
                            chat_id=chat_id,
                            text=chunk_text,
                            parse_mode="Markdown",
                            disable_web_page_preview=True
                        )
                    except Exception as send_err:
                        print(f"Markdown send failed: {send_err}. Sending as plain text...")
                        await bot.send_message(
                            chat_id=chat_id,
                            text=chunk_text,
                            disable_web_page_preview=True
                        )

                await status_msg.edit_text(f"⏳ Downloading {len(file_list)} videos to this chat...")
                any_sent = False
                for idx, item in enumerate(file_list):
                    item_url = item.get("directUrl")
                    item_name = item.get("filename") or f"video_{idx+1}.mp4"
                    if item_url:
                        sent = await download_and_send_video(
                            direct_url=item_url,
                            filename=item_name,
                            cookies=cookies,
                            chat_id=chat_id,
                            bot=bot,
                            file_index=idx+1,
                            total_files=len(file_list)
                        )
                        if sent:
                            any_sent = True
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                return any_sent

            direct_url = data.get("directUrl")
            filename = data.get("filename", "video.mp4")

            if not direct_url:
                await status_msg.edit_text(f"❌ {prefix}Could not find a valid video stream in that link.")
                return False

            return await download_and_send_video(
                direct_url=direct_url,
                filename=filename,
                cookies=cookies,
                chat_id=chat_id,
                bot=bot,
                status_msg=status_msg
            )

    except Exception as e:
        try:
            await status_msg.edit_text(f"❌ {prefix}An error occurred: {str(e)}")
        except Exception:
            pass
        return False

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_chat:
        return
    text = update.message.text or update.message.caption
    if not text:
        return

    full_urls = re.findall(r"(https?://[^\s]+)", text)
    terabox_urls = [u for u in full_urls if any(d in u for d in ["terabox", "1024tera", "nephobox", "4funbox", "mirrobox", "momerybox", "terafileshare", "terashare", "freeterabox"])]

    if not terabox_urls:
        return

    user_msg = update.message
    chat_id = update.effective_chat.id
    bot = context.bot

    for idx, url in enumerate(terabox_urls):
        await process_single_url(
            url=url,
            chat_id=chat_id,
            bot=bot,
            url_index=idx + 1 if len(terabox_urls) > 1 else None,
            total_urls=len(terabox_urls) if len(terabox_urls) > 1 else None
        )

    # After all videos for all URLs in this message have completed, auto-delete user message
    try:
        await user_msg.delete()
    except Exception as del_err:
        print(f"Could not auto-delete user message: {del_err}")

def main():
    import time
    print("Waiting 5 seconds for network interface to stabilize...")
    time.sleep(5)
    
    # Initialize static-ffmpeg to download and add ffmpeg/ffprobe to system PATH
    try:
        import static_ffmpeg
        print("Initializing static-ffmpeg...")
        static_ffmpeg.add_paths()
        print("static-ffmpeg initialized successfully.")
    except Exception as ffmpeg_err:
        print(f"Warning: Failed to initialize static-ffmpeg: {ffmpeg_err}")
    
    if not TELEGRAM_BOT_TOKEN:
        print("ERROR: TELEGRAM_BOT_TOKEN is missing from .env file!")
        return

    # Check if bot polling is explicitly disabled
    if os.getenv("DISABLE_BOT_POLLING") == "true":
        print("⚠️ Bot polling is explicitly disabled via DISABLE_BOT_POLLING environment variable.")
        import time
        while True:
            time.sleep(3600)

    print("Starting Telegram Bot...")
    local_api_url = os.getenv("TELEGRAM_LOCAL_API_URL")
    transport = httpx.AsyncHTTPTransport(retries=3)
    request_config = HTTPXRequest(
        connect_timeout=20.0,
        read_timeout=20.0,
        write_timeout=20.0,
        pool_timeout=5.0,
        media_write_timeout=60.0,
        httpx_kwargs={"transport": transport}
    )

    if local_api_url:
        print(f"Using Local Bot API Server: {local_api_url}")
        app = (
            Application.builder()
            .token(TELEGRAM_BOT_TOKEN)
            .base_url(f"{local_api_url}/bot")
            .base_file_url(f"{local_api_url}/file/bot")
            .local_mode(True)
            .request(request_config)
            .build()
        )
    else:
        app = Application.builder().token(TELEGRAM_BOT_TOKEN).request(request_config).build()

    app.add_handler(CommandHandler("start", start, block=False))
    app.add_handler(CommandHandler("setcookie", setcookie, block=False))
    app.add_handler(CommandHandler("cookiestatus", cookie_status, block=False))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle_message, block=False))

    print("Bot is polling for messages. Press Ctrl+C to stop.")
    app.run_polling(bootstrap_retries=5)

if __name__ == "__main__":
    import sys
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    main()
