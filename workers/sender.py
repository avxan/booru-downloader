import asyncio
import logging
import os
import time
import json
import re
import urllib.parse
import hashlib
import gc
import ctypes
import aiohttp
from pathlib import Path
from PIL import Image
import imagehash
from aiogram import Bot
from aiogram.types import FSInputFile
from aiogram.exceptions import TelegramRetryAfter, TelegramAPIError, TelegramServerError, TelegramNetworkError
from config import TMP_DIR, MAX_FILE_SIZE_BYTES
import config

try:
    _libc = ctypes.CDLL("libc.so.6")
except Exception:
    _libc = None

def force_memory_cleanup():
    """Forces Python garbage collection and returns free memory arenas from glibc to the OS."""
    gc.collect()
    if _libc and hasattr(_libc, "malloc_trim"):
        try:
            _libc.malloc_trim(0)
        except Exception:
            pass
from database import (
    MAX_POST_RETRIES,
    get_next_pending_post,
    mark_post_status,
    mark_post_uploaded,
    record_post_failure,
    update_post_caption,
    get_post_by_id,
    find_duplicate_post,
    find_all_duplicate_posts,
    add_duplicate_pair,
    get_linked_duplicate_posts,
    get_duplicate_whitelist_for_post,
    delete_topic,
    reset_failed_posts,
    set_topic_pause,
    update_post_artists_characters
)
from blacklist import is_blacklisted, log_blacklisted_post
from bot.ui import format_caption, append_duplicate_link, get_duplicate_kb
from sites.rx_classifier import classify_tags, is_series_or_copyright
from sites.nz import NozomiResolver

logger = logging.getLogger(__name__)

def compute_file_md5(filepath: Path) -> str:
    h = hashlib.md5()
    try:
        with open(filepath, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:
        logger.warning(f"Could not compute MD5 for {filepath}: {e}")
        return ""

def analyze_image(filepath: Path) -> tuple[str, int, int]:
    """Extracts perceptual hash and original (width, height) in a single image open."""
    try:
        with Image.open(filepath) as img:
            orig_width, orig_height = img.size
            img.draft("L", (256, 256))
            img.thumbnail((256, 256), Image.Resampling.BILINEAR)
            return str(imagehash.phash(img)), orig_width, orig_height
    except Exception:
        return "", 0, 0

def compute_image_phash(filepath: Path) -> str:
    return analyze_image(filepath)[0]

def can_send_as_telegram_photo(width: int, height: int, file_size: int) -> bool:
    """Checks Telegram sendPhoto limits (<=10MB, w+h<=10000, aspect ratio<=20) before uploading."""
    if file_size > MAX_PHOTO_SIZE_BYTES:
        return False
    if width <= 0 or height <= 0:
        return True
    if width + height > 10000:
        return False
    if max(width / height, height / width) > 20.0:
        return False
    return True

IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
VIDEO_EXTENSIONS = {"mp4", "webm", "mov"}
ANIMATION_EXTENSIONS = {"gif"}

def cleanup_temp_dir(max_age_seconds: int = 1800) -> int:
    """Deletes temporary files in TMP_DIR older than max_age_seconds to prevent disk leaks."""
    now = time.time()
    deleted = 0
    try:
        for p in TMP_DIR.glob("*"):
            if p.is_file():
                try:
                    if now - p.stat().st_mtime > max_age_seconds:
                        p.unlink()
                        deleted += 1
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"Error during cleanup of TMP_DIR: {e}")
    return deleted

async def convert_to_telegram_mp4(src_path: Path, dest_path: Path) -> bool:
    """
    Converts .webm, .gif, or other video formats to Telegram-compatible H.264/AAC .mp4
    with yuv420p pixel format, even dimensions (pad), and +faststart flag for native streaming playback.
    Adds a silent AAC audio track if the source has no audio (e.g. GIFs) to ensure Telegram clients
    treat it as a full native video player with scrubber timeline rather than an auto-looping GIF.
    Includes a 90-second timeout to prevent corrupted videos from hanging the sender indefinitely.
    """
    try:
        # Check if source has an existing audio stream (15s timeout)
        has_audio = False
        try:
            probe_cmd = [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_streams", str(src_path)
            ]
            proc = await asyncio.create_subprocess_exec(
                *probe_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            if proc.returncode == 0 and stdout:
                probe_data = json.loads(stdout)
                has_audio = any(s.get("codec_type") == "audio" for s in probe_data.get("streams", []))
        except Exception as e:
            logger.warning(f"Audio probe failed for {src_path}: {e}")

        if has_audio:
            cmd = [
                "ffmpeg",
                "-i", str(src_path),
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-preset", "veryfast",
                "-crf", "23",
                "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:a", "aac",
                "-b:a", "128k",
                "-movflags", "+faststart",
                "-y", str(dest_path)
            ]
        else:
            # GIF or silent video: inject silent AAC audio so Telegram treats it as a full video
            cmd = [
                "ffmpeg",
                "-i", str(src_path),
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-c:v", "libx264",
                "-pix_fmt", "yuv420p",
                "-preset", "veryfast",
                "-crf", "23",
                "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:a", "aac",
                "-b:a", "64k",
                "-shortest",
                "-movflags", "+faststart",
                "-y", str(dest_path)
            ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=90)
        except asyncio.TimeoutError:
            logger.error(f"FFmpeg conversion timed out after 90s for {src_path}. Killing process.")
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            if dest_path.exists():
                try:
                    dest_path.unlink()
                except Exception:
                    pass
            return False

        return proc.returncode == 0 and dest_path.exists() and dest_path.stat().st_size > 0
    except Exception as e:
        logger.error(f"Error converting {src_path} to MP4: {e}")
        return False

async def get_video_meta_and_thumb(video_path: Path, thumb_path: Path) -> tuple[int, int, int, bool]:
    """
    Extracts width, height, duration via ffprobe and generates a JPEG thumbnail.
    Returns (width, height, duration, has_thumb).
    """
    width, height, duration = 0, 0, 0
    try:
        cmd = [
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_format", "-show_streams", str(video_path)
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        if proc.returncode == 0 and stdout:
            data = json.loads(stdout)
            for s in data.get("streams", []):
                if s.get("codec_type") == "video":
                    width = int(s.get("width", 0))
                    height = int(s.get("height", 0))
                    raw_dur = s.get("duration") or data.get("format", {}).get("duration", 0)
                    try:
                        duration = int(float(raw_dur))
                    except (ValueError, TypeError):
                        duration = 0
                    break
    except Exception as e:
        logger.warning(f"Could not extract video metadata from {video_path}: {e}")

    # Generate thumbnail frame at 1s (or 0s if short)
    has_thumb = False
    try:
        ss_time = "00:00:01" if duration > 1 else "00:00:00"
        thumb_cmd = [
            "ffmpeg",
            "-ss", ss_time,
            "-i", str(video_path),
            "-vframes", "1",
            "-q:v", "2",
            "-y", str(thumb_path)
        ]
        tproc = await asyncio.create_subprocess_exec(
            *thumb_cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        await asyncio.wait_for(tproc.communicate(), timeout=15)
        has_thumb = tproc.returncode == 0 and thumb_path.exists() and thumb_path.stat().st_size > 0
    except Exception as e:
        logger.warning(f"Could not generate thumbnail for {video_path}: {e}")

    return width, height, duration, has_thumb

async def download_file(session: aiohttp.ClientSession, url: str, dest_path: Path) -> tuple[str, int]:
    """
    Downloads file from URL to dest_path.
    If Content-Length header is present and > MAX_FILE_SIZE_BYTES, skips download early.
    Returns (status, file_size), where status is 'ok', 'too_large', or 'failed'.
    """
    try:
        timeout = aiohttp.ClientTimeout(connect=20, sock_read=45, total=300)
        req_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        if "gold-usergeneratedcontent.net" in url:
            req_headers["Referer"] = "https://nozomi.la/"
        elif "gelbooru.com" in url:
            req_headers["Referer"] = "https://gelbooru.com/"

        async with session.get(url, headers=req_headers, timeout=timeout) as resp:
            if resp.status == 200:
                content_type = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in content_type:
                    logger.warning(f"Download returned HTML content instead of media for {url} (final: {resp.url})")
                    return "failed", 0

                cl_header = resp.headers.get("Content-Length")
                content_length = int(cl_header) if cl_header and cl_header.isdigit() else 0
                if content_length > MAX_FILE_SIZE_BYTES:
                    logger.info(f"File at {url} is {content_length} bytes (>50MB). Skipping full download.")
                    return "too_large", content_length

                downloaded = 0
                with open(dest_path, "wb") as f:
                    while True:
                        chunk = await resp.content.read(64 * 1024)
                        if not chunk:
                            break
                        if downloaded == 0 and chunk.startswith((b"<!DOCTYPE", b"<html", b"<?xml", b"{\"", b"['")):
                            logger.warning(f"Downloaded stream contains HTML/markup instead of media for {url}")
                            try:
                                dest_path.unlink()
                            except Exception:
                                pass
                            return "failed", 0

                        downloaded += len(chunk)
                        if downloaded > MAX_FILE_SIZE_BYTES:
                            logger.info(f"File exceeded 50MB during download ({downloaded} bytes). Aborting stream.")
                            try:
                                dest_path.unlink()
                            except Exception:
                                pass
                            return "too_large", downloaded
                        f.write(chunk)
                return "ok", downloaded
            elif resp.status in (404, 410):
                logger.warning(f"File permanently missing (HTTP {resp.status}) at {url}")
                return "not_found", 0
            else:
                logger.warning(f"Download returned transient HTTP {resp.status} for {url}")
                return "transient_error", 0
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.warning(f"Transient network error downloading {url}: {e}")
        try:
            if dest_path.exists():
                dest_path.unlink()
        except Exception:
            pass
        return "transient_error", 0
    except Exception as e:
        logger.error(f"Error downloading {url}: {e}")
        try:
            if dest_path.exists():
                dest_path.unlink()
        except Exception:
            pass
        return "failed", 0

MAX_PHOTO_SIZE_BYTES = 10 * 1024 * 1024  # Telegram send_photo hard limit (10MB)

async def fetch_gelbooru_metadata(session: aiohttp.ClientSession, remote_id: int, source_url: str = "") -> tuple[list[str], list[str], str]:
    """
    Extracts exact artists, characters and original full media URL directly from Gelbooru post view HTML.
    Gelbooru groups tags by class in HTML:
      <li class="tag-type-artist">...<a ...>name</a>
      <li class="tag-type-character">...<a ...>name</a>
    And provides full original image link:
      <li><a href="https://img4.gelbooru.com/images/..." ...>Original image</a></li>
    Returns (artists, characters, original_file_url).
    """
    url = source_url or f"https://gelbooru.com/index.php?page=post&s=view&id={remote_id}"
    artists: list[str] = []
    characters: list[str] = []
    original_url: str = ""
    try:
        gb_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://gelbooru.com/"
        }
        async with session.get(url, headers=gb_headers, timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status == 200:
                html = await resp.text()
                # Extract artists
                for a in re.findall(r'<li class="tag-type-artist">(?:<span[^>]*>.*?</span>)?\s*<a[^>]+>([^<]+)</a>', html, re.DOTALL):
                    clean_a = a.strip().replace(" ", "_")
                    if clean_a:
                        artists.append(clean_a)
                # Extract characters
                for c in re.findall(r'<li class="tag-type-character">(?:<span[^>]*>.*?</span>)?\s*<a[^>]+>([^<]+)</a>', html, re.DOTALL):
                    clean_c = c.strip().replace(" ", "_")
                    if clean_c:
                        characters.append(clean_c)
                # Extract original image URL
                m_orig = re.search(r'<li><a href="([^"]+)"[^>]*>Original image</a>', html)
                if m_orig:
                    original_url = m_orig.group(1).strip()
    except Exception as e:
        logger.warning(f"Error fetching Gelbooru HTML metadata for #{remote_id}: {e}")

    return list(dict.fromkeys(artists)), list(dict.fromkeys(characters)), original_url

def _is_too_large_error(err_msg_lower: str) -> bool:
    return any(
        needle in err_msg_lower
        for needle in ("request entity too large", "entity too large", "413", "file is too big")
    )

async def send_too_large_notice(bot: Bot, post, caption: str, download_url: str, size_bytes: int) -> bool:
    """Sends a direct-link fallback message for files exceeding Telegram's upload limit."""
    size_mb = size_bytes / (1024 * 1024)
    text_message = (
        f"{caption}\n\n"
        f"<i>File exceeds Telegram 50 MB upload limit ({size_mb:.1f} MB). "
        f"<a href='{download_url}'>Direct file link</a></i>"
    )
    txt_msg = await bot.send_message(
        chat_id=post.chat_id,
        message_thread_id=post.topic_id,
        text=text_message,
        parse_mode="HTML"
    )
    if getattr(txt_msg, "message_thread_id", None) != post.topic_id:
        try:
            await bot.delete_message(chat_id=post.chat_id, message_id=txt_msg.message_id)
        except Exception:
            pass
        await delete_topic(post.chat_id, post.topic_id, purge_meta=True)
        return False
    await mark_post_status(post.id, "too_large")
    return True

async def record_and_log_transient(post, reason: str, min_cooldown: float = 0.0) -> None:
    """Persists retry count and exponential backoff so download/upload errors cannot spin infinitely."""
    attempts, permanent = await record_post_failure(
        post.id,
        reason,
        min_cooldown=min_cooldown,
        max_retries=MAX_POST_RETRIES,
    )
    if permanent:
        logger.warning(
            f"Post #{post.remote_id} ({post.site}, id={post.id}) failed {attempts}/{MAX_POST_RETRIES} times "
            f"({reason}). Marking as permanently failed."
        )
    else:
        logger.warning(
            f"Transient error for post #{post.remote_id} ({post.site}, id={post.id}) "
            f"[attempt {attempts}/{MAX_POST_RETRIES}]: {reason}. Backing off before retry."
        )

async def run_sender(bot: Bot):
    """
    Background worker that downloads pending media files to a temporary
    buffer, sends them to Telegram topics, and immediately deletes them.
    """
    logger.info("Sender worker started.")
    
    # Clean up any leftover temporary files from previous killed runs
    cleaned = cleanup_temp_dir(max_age_seconds=300)
    if cleaned > 0:
        logger.info(f"Startup cleanup: removed {cleaned} leftover temporary files.")

    # Automatically reset previously failed posts so they get retried with new handlers
    try:
        recovered = await reset_failed_posts()
        if recovered > 0:
            logger.info(f"Reset {recovered} previously failed posts to pending status.")
    except Exception as e:
        logger.warning(f"Could not reset failed posts: {e}")

    last_recovery_time = asyncio.get_event_loop().time()
    last_cleanup_time = asyncio.get_event_loop().time()
    last_memory_cleanup_time = asyncio.get_event_loop().time()

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) BooruDownloader/1.0"
    }

    connector = aiohttp.TCPConnector(resolver=NozomiResolver(), limit=50)
    async with aiohttp.ClientSession(
        connector=connector,
        headers=headers,
        cookie_jar=aiohttp.DummyCookieJar()
    ) as session:
        while True:
            try:
                now = asyncio.get_event_loop().time()

                # Periodic memory compaction and OS RAM release every 5 minutes
                if now - last_memory_cleanup_time > 300:
                    last_memory_cleanup_time = now
                    force_memory_cleanup()
                # Periodic recovery check every 15 minutes for any transient failures
                now = asyncio.get_event_loop().time()
                if now - last_recovery_time > 900:
                    last_recovery_time = now
                    try:
                        recovered = await reset_failed_posts()
                        if recovered > 0:
                            logger.info(f"Auto-recovered {recovered} failed posts to pending queue.")
                    except Exception as e:
                        logger.warning(f"Periodic recovery check error: {e}")

                # Periodic cleanup of old temp files every hour
                if now - last_cleanup_time > 3600:
                    last_cleanup_time = now
                    del_cnt = cleanup_temp_dir(max_age_seconds=1800)
                    if del_cnt > 0:
                        logger.info(f"Hourly cleanup: removed {del_cnt} stale temporary files.")
                post = await get_next_pending_post()
                if not post:
                    await asyncio.sleep(4)
                    continue

                # Safety check against newly added blacklist tags
                blocked, blocked_tag = is_blacklisted(post.tags)
                if blocked:
                    logger.info(
                        f"Post #{post.id} ({post.site} #{post.remote_id}) skipped: blacklisted by '{blocked_tag}'"
                    )
                    await mark_post_status(post.id, "blacklisted", error_msg=f"blacklisted by {blocked_tag}")
                    log_blacklisted_post(
                        site=post.site,
                        remote_id=post.remote_id,
                        source_url=post.source_url or "",
                        blocked_tag=blocked_tag,
                        topic_id=post.topic_id
                    )
                    continue

                ext = post.file_ext.lower()
                temp_filename = f"{post.site}_{post.remote_id}_{post.id}.{ext or 'bin'}"
                temp_filepath = TMP_DIR / temp_filename

                artists = post.artists
                characters = post.characters

                # Clean any series/copyright false positives from characters
                if characters:
                    clean_chars = [c.strip() for c in characters.split(",") if c.strip() and not is_series_or_copyright(c.strip())]
                    characters = ", ".join(clean_chars)

                download_url = post.file_url

                if post.site == "gb":
                    try:
                        gb_artists, gb_chars, gb_orig = await fetch_gelbooru_metadata(session, post.remote_id, post.source_url)
                        if gb_artists:
                            artists = ", ".join(gb_artists)
                        characters = ", ".join(gb_chars)
                        if gb_orig:
                            download_url = gb_orig
                            m_ext = gb_orig.split(".")[-1].split("?")[0].lower() if "." in gb_orig else ""
                            if m_ext:
                                ext = m_ext
                                temp_filename = f"{post.site}_{post.remote_id}_{post.id}.{ext}"
                                temp_filepath = TMP_DIR / temp_filename
                        await update_post_artists_characters(post.id, artists, characters)
                    except Exception as e:
                        logger.warning(f"Error fetching Gelbooru HTML metadata for post {post.id}: {e}")
                elif post.site in ("rx", "rp"):
                    try:
                        cls_artists, cls_chars = await classify_tags(
                            session, post.site, post.tags, source_url=post.source_url or ""
                        )
                        if cls_artists:
                            artists = ", ".join(cls_artists)
                        if cls_chars:
                            characters = ", ".join(cls_chars)
                        await update_post_artists_characters(post.id, artists, characters)
                    except Exception as e:
                        logger.warning(f"On-the-fly classification error for post {post.id}: {e}")

                caption = format_caption(
                    site=post.site,
                    remote_id=post.remote_id,
                    source_url=post.source_url,
                    artists=artists,
                    characters=characters,
                    tags=post.tags,
                    part_index=post.part_index,
                    total_parts=post.total_parts
                )

                # Download file to local temp buffer with early >50MB check
                dl_status, dl_size = await download_file(session, download_url, temp_filepath)
                if dl_status == "too_large":
                    await send_too_large_notice(bot, post, caption, download_url, dl_size)
                    continue
                elif dl_status == "transient_error":
                    await record_and_log_transient(post, f"Transient download error ({post.site})")
                    await asyncio.sleep(2)
                    continue
                elif dl_status != "ok":
                    logger.warning(f"Media permanently unavailable ({dl_status}) for post #{post.remote_id} ({post.site}). Sending placeholder card.")
                    text_message = (
                        f"{caption}\n\n"
                        f"<i>Media unavailable on source server (file removed or 404). "
                        f"<a href='{post.source_url}'>View source post</a></i>"
                    )
                    try:
                        txt_msg = await bot.send_message(
                            chat_id=post.chat_id,
                            message_thread_id=post.topic_id,
                            text=text_message,
                            parse_mode="HTML"
                        )
                        if getattr(txt_msg, "message_thread_id", None) != post.topic_id:
                            try:
                                await bot.delete_message(chat_id=post.chat_id, message_id=txt_msg.message_id)
                            except Exception:
                                pass
                            await delete_topic(post.chat_id, post.topic_id, purge_meta=True)
                            continue
                        await mark_post_status(post.id, "uploaded")
                    except Exception as placeholder_err:
                        logger.error(f"Failed to send placeholder for post {post.id}: {placeholder_err}")
                        await record_and_log_transient(post, f"Placeholder send failed ({dl_status}): {placeholder_err}")
                    continue

                # Convert .webm and .gif to .mp4 so Telegram clients play them as native videos with controls and preview
                if ext in ("webm", "gif", "mov"):
                    converted_path = temp_filepath.with_suffix(".mp4")
                    logger.info(f"Converting {ext.upper()} post #{post.remote_id} to MP4 for native Telegram video playback...")
                    if await convert_to_telegram_mp4(temp_filepath, converted_path):
                        try:
                            temp_filepath.unlink()
                        except Exception:
                            pass
                        temp_filepath = converted_path
                        ext = "mp4"
                    else:
                        logger.warning(f"{ext.upper()} conversion failed for post {post.id}, sending original file")

                try:
                    file_size = temp_filepath.stat().st_size
                    if file_size == 0:
                        logger.warning(f"Downloaded file for post #{post.remote_id} ({post.site}) is 0 bytes (empty/corrupted).")
                        await mark_post_status(post.id, "failed", "Downloaded file is 0 bytes", permanent=True)
                        continue

                    # Deduplication (MD5 and visual pHash) and image dimension check
                    file_md5 = compute_file_md5(temp_filepath)
                    file_phash, img_width, img_height = analyze_image(temp_filepath) if ext in IMAGE_EXTENSIONS else ("", 0, 0)

                    matched_duplicates = await find_all_duplicate_posts(
                        chat_id=post.chat_id,
                        tg_topic_id=post.topic_id,
                        md5=file_md5,
                        phash=file_phash,
                        current_post_id=post.id
                    )

                    clean_chat_id = str(abs(post.chat_id))[3:] if str(post.chat_id).startswith("-100") else str(abs(post.chat_id))

                    duplicate_info = None
                    if matched_duplicates:
                        logger.info(f"Duplicate detected for post #{post.remote_id} ({post.site}) -> matches {len(matched_duplicates)} post(s)")
                        links = [
                            f"<a href='https://t.me/c/{clean_chat_id}/{post.topic_id}/{p['tg_message_id']}'>Post #{p['tg_message_id']}</a>"
                            for p in matched_duplicates if p.get("tg_message_id")
                        ]
                        duplicate_info = {
                            "links": links
                        }

                    # Reformat caption with duplicate information if applicable
                    caption = format_caption(
                        site=post.site,
                        remote_id=post.remote_id,
                        source_url=post.source_url,
                        artists=artists,
                        characters=characters,
                        tags=post.tags,
                        part_index=post.part_index,
                        total_parts=post.total_parts,
                        duplicate_info=duplicate_info
                    )

                    if file_size > MAX_FILE_SIZE_BYTES:
                        # Telegram Bot API cannot upload files > ~50MB
                        logger.info(f"Post {post.id} is > limit ({file_size} bytes). Sending link fallback.")
                        await send_too_large_notice(bot, post, caption, download_url, file_size)
                    else:
                        input_file = FSInputFile(temp_filepath)
                        post_reply_markup = get_duplicate_kb(post.id) if matched_duplicates else None
                        
                        sent_msg = None
                        if ext in IMAGE_EXTENSIONS:
                            if can_send_as_telegram_photo(img_width, img_height, file_size):
                                try:
                                    sent_msg = await bot.send_photo(
                                        chat_id=post.chat_id,
                                        message_thread_id=post.topic_id,
                                        photo=input_file,
                                        caption=caption,
                                        parse_mode="HTML",
                                        reply_markup=post_reply_markup
                                    )
                                except TelegramAPIError as photo_err:
                                    photo_err_lower = str(photo_err).lower()
                                    if "too big for a photo" in photo_err_lower or "photo_invalid_dimensions" in photo_err_lower or "image_process_failed" in photo_err_lower:
                                        logger.info(f"send_photo rejected for post {post.id} ({photo_err}), sending as uncompressed document")
                                        sent_msg = await bot.send_document(
                                            chat_id=post.chat_id,
                                            message_thread_id=post.topic_id,
                                            document=input_file,
                                            caption=caption,
                                            parse_mode="HTML",
                                            reply_markup=post_reply_markup
                                        )
                                    else:
                                        raise
                            else:
                                # Image exceeds Telegram photo size (>10MB) or dimension/aspect limits: send directly as document
                                logger.info(
                                    f"Post #{post.remote_id} image ({img_width}x{img_height}, {file_size} bytes) "
                                    f"outside sendPhoto limits. Sending as uncompressed document."
                                )
                                sent_msg = await bot.send_document(
                                    chat_id=post.chat_id,
                                    message_thread_id=post.topic_id,
                                    document=input_file,
                                    caption=caption,
                                    parse_mode="HTML",
                                    reply_markup=post_reply_markup
                                )
                        elif ext in VIDEO_EXTENSIONS:
                            thumb_path = temp_filepath.with_suffix(".jpg")
                            width, height, duration, has_thumb = await get_video_meta_and_thumb(temp_filepath, thumb_path)
                            thumb_input = FSInputFile(thumb_path) if has_thumb else None
                            try:
                                sent_msg = await bot.send_video(
                                    chat_id=post.chat_id,
                                    message_thread_id=post.topic_id,
                                    video=input_file,
                                    thumbnail=thumb_input,
                                    width=width or None,
                                    height=height or None,
                                    duration=duration or None,
                                    supports_streaming=True,
                                    caption=caption,
                                    parse_mode="HTML",
                                    reply_markup=post_reply_markup
                                )
                            finally:
                                if thumb_path.exists():
                                    try:
                                        thumb_path.unlink()
                                    except Exception:
                                        pass
                        elif ext in ANIMATION_EXTENSIONS:
                            sent_msg = await bot.send_animation(
                                chat_id=post.chat_id,
                                message_thread_id=post.topic_id,
                                animation=input_file,
                                caption=caption,
                                parse_mode="HTML",
                                reply_markup=post_reply_markup
                            )
                        else:
                            sent_msg = await bot.send_document(
                                chat_id=post.chat_id,
                                message_thread_id=post.topic_id,
                                document=input_file,
                                caption=caption,
                                parse_mode="HTML",
                                reply_markup=post_reply_markup
                            )

                        # Verify message was sent to the requested topic rather than diverted to General
                        actual_tid = getattr(sent_msg, "message_thread_id", None) if sent_msg else None
                        if actual_tid != post.topic_id:
                            logger.warning(
                                f"Message for topic {post.topic_id} was redirected by Telegram to thread {actual_tid}. "
                                f"Deleting message {sent_msg.message_id} and purging topic {post.topic_id}."
                            )
                            if sent_msg:
                                try:
                                    await bot.delete_message(chat_id=post.chat_id, message_id=sent_msg.message_id)
                                except Exception:
                                    pass
                            await delete_topic(post.chat_id, post.topic_id, purge_meta=True)
                            continue

                        await mark_post_uploaded(
                            post_id=post.id,
                            tg_message_id=sent_msg.message_id,
                            md5=file_md5,
                            phash=file_phash,
                            duplicate_of_id=matched_duplicates[0]["id"] if matched_duplicates else 0,
                            caption=caption
                        )
                        logger.info(f"Post #{post.remote_id} ({post.site}) sent to topic {post.topic_id} (msg_id: {sent_msg.message_id})")

                        # Cross-link duplicate posts if found
                        if matched_duplicates:
                            new_post_tg_link = f"https://t.me/c/{clean_chat_id}/{post.topic_id}/{sent_msg.message_id}"
                            new_link_tag = f"<a href='{new_post_tg_link}'>Post #{sent_msg.message_id}</a>"

                            for mp in matched_duplicates:
                                mp_id = mp["id"]
                                mp_msg_id = mp.get("tg_message_id")
                                if not mp_msg_id:
                                    continue
                                await add_duplicate_pair(post.id, mp_id)

                                try:
                                    mp_record = await get_post_by_id(mp_id)
                                    mp_caption = (mp_record.get("caption") if mp_record else None) or mp.get("caption") or ""

                                    if mp_caption and new_link_tag not in mp_caption:
                                        new_mp_caption = append_duplicate_link(mp_caption, new_link_tag)
                                        if len(new_mp_caption) <= 1024:
                                            await bot.edit_message_caption(
                                                chat_id=post.chat_id,
                                                message_id=mp_msg_id,
                                                caption=new_mp_caption,
                                                parse_mode="HTML",
                                                reply_markup=get_duplicate_kb(mp_id)
                                            )
                                            await update_post_caption(mp_id, new_mp_caption)
                                            logger.info(f"Updated duplicate post #{mp_id} caption with cross-link to #{post.id}")
                                except Exception as e:
                                    logger.warning(f"Could not edit caption of duplicate post #{mp_id}: {e}")

                except TelegramRetryAfter as e:
                    logger.warning(f"Telegram FloodWait: sleeping for {e.retry_after}s.")
                    await record_and_log_transient(
                        post,
                        f"Telegram FloodWait ({e.retry_after}s)",
                        min_cooldown=float(e.retry_after) + 1.0,
                    )
                    await asyncio.sleep(e.retry_after)
                    continue
                except (TelegramServerError, TelegramNetworkError) as e:
                    err_msg = str(e).lower()
                    if _is_too_large_error(err_msg):
                        logger.warning(f"Telegram rejected post #{post.remote_id} (id={post.id}) as too large ({file_size} bytes). Sending link fallback.")
                        try:
                            await send_too_large_notice(bot, post, caption, download_url, file_size)
                        except Exception as fallback_err:
                            logger.error(f"Failed to send too_large notice for post {post.id}: {fallback_err}")
                            await mark_post_status(post.id, "too_large", str(e))
                        continue
                    await record_and_log_transient(post, f"Telegram network/server error: {e}")
                    await asyncio.sleep(5)
                    continue
                except TelegramAPIError as e:
                    err_msg = str(e).lower()
                    logger.error(f"Telegram API error while sending post {post.id}: {e}")
                    if _is_too_large_error(err_msg):
                        try:
                            await send_too_large_notice(bot, post, caption, download_url, file_size)
                        except Exception as fallback_err:
                            logger.error(f"Failed to send too_large notice for post {post.id}: {fallback_err}")
                            await mark_post_status(post.id, "too_large", str(e))
                        continue
                    if "thread not found" in err_msg or "message_thread_id_invalid" in err_msg:
                        logger.warning(f"Topic {post.topic_id} was deleted in Telegram. Purging topic from database.")
                        await delete_topic(post.chat_id, post.topic_id, purge_meta=True)
                        continue
                    if any(w in err_msg for w in (
                        "bot was kicked", "chat not found", "chat_write_forbidden",
                        "not enough rights", "have no rights", "bot is not a member", "user is deactivated",
                        "topic_closed"
                    )):
                        logger.warning(f"Bot restricted or topic closed in chat {post.chat_id} ({e}). Pausing topic #{post.topic_id}.")
                        await set_topic_pause(post.chat_id, post.topic_id, is_paused=True)
                        await mark_post_status(post.id, "failed", f"Chat access lost or topic closed: {e}")
                        continue
                    if any(w in err_msg for w in (
                        "timeout", "connection reset", "timed out", "too many requests",
                        "bad gateway", "service unavailable", "internal server error",
                        "gateway timeout", "failed to fetch"
                    )):
                        await record_and_log_transient(post, f"Telegram transient API error: {e}")
                        await asyncio.sleep(5)
                        continue
                    await mark_post_status(post.id, "failed", str(e), permanent=True)
                finally:
                    # Clean up temporary files for this post immediately
                    base_stem = temp_filepath.stem
                    for p in TMP_DIR.glob(f"{base_stem}*"):
                        try:
                            p.unlink()
                        except Exception as e:
                            logger.error(f"Failed to delete temp file {p}: {e}")

                # Rate limit delay between sends
                await asyncio.sleep(config.SEND_INTERVAL_SECONDS)

            except asyncio.CancelledError:
                logger.info("Sender worker stopped.")
                break
            except Exception as e:
                logger.exception(f"Unexpected error in sender worker: {e}")
                await asyncio.sleep(5)
