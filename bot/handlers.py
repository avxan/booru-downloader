import asyncio
import logging
from aiogram import Router, types, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import InputRichMessage, EphemeralMessageParameters, ReplyParameters, FSInputFile, BufferedInputFile, InputMediaPhoto
from aiogram.exceptions import TelegramBadRequest
import html
import aiohttp
import time
import config
from sites.query_parser import (
    QuerySyntaxError,
    UnsupportedSiteFilterError,
    compile_query_for_site,
    parse_query_to_dnf,
)
from database import (
    add_or_update_topic,
    get_topics_for_thread,
    delete_topic,
    set_topic_pause,
    resume_topic_backfill,
    get_topic_stats,
    clear_topic_queue,
    save_topic_meta,
    get_topic_meta,
    get_post_by_id,
    mark_post_status,
    update_post_caption,
    get_linked_duplicate_posts,
    unlink_duplicate_post,
    add_duplicate_whitelist_pair,
    remove_duplicate_pair,
    count_duplicate_links_for_post,
)
from bot.ui import (
    format_status,
    format_dashboard_rich,
    format_ephemeral_status_rich,
    format_ephemeral_status,
    format_help_rich,
    format_help_text,
    format_test_results_rich,
    format_test_results_text,
    get_duplicate_kb,
    remove_duplicate_from_caption,
    strip_all_duplicates_from_caption,
    get_deleted_placeholder_bytes,
)

logger = logging.getLogger(__name__)
router = Router()

SUPPORTED_SITES = ("rx", "en", "rp", "nz", "gb")

async def is_authorized(event: types.Message | types.CallbackQuery) -> bool:
    """
    Checks if the user is an admin allowed to configure the bot
    """
    user = event.from_user
    if not user:
        return False
        
    user_id = user.id
    if config.ADMIN_IDS and user_id in config.ADMIN_IDS:
        return True

    # Fallback if ADMIN_IDS not set
    chat = event.message.chat if isinstance(event, types.CallbackQuery) and event.message else (getattr(event, "chat", None))
    if not chat:
        return False
    try:
        member = await chat.get_member(user_id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False

async def is_user_admin(chat: types.Chat, user_id: int) -> bool:
    """
    Checks if user is admin via CallbackQuery
    """
    if config.ADMIN_IDS and user_id in config.ADMIN_IDS:
        return True

    # Fallback if ADMIN_IDS not set
    try:
        member = await chat.get_member(user_id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False

async def refresh_topic_dashboard(bot, chat_id: int, topic_id: int, message_id: int = None, fallback_topic_name: str = ""):
    """
    Updates the pinned dashboard with fresh topics, pause state, and rich buttons
    If message_id is not given, fetches it from topic_meta
    Creates and pins a new dashboard if none exists
    """
    try:
        meta = await get_topic_meta(chat_id, topic_id)
        target_msg_id = message_id or (meta.get("pinned_msg_id") if meta else None)
        topic_name = (meta.get("topic_name") if meta else "") or fallback_topic_name or f"Topic {topic_id}"
        
        topics = await get_topics_for_thread(chat_id, topic_id)
        rich_html = format_dashboard_rich(topic_name=topic_name, topic_id=topic_id, topics=topics)

        if target_msg_id and target_msg_id > 0:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=target_msg_id,
                    rich_message=InputRichMessage(html=rich_html)
                )
                return target_msg_id
            except TelegramBadRequest as br:
                if "message is not modified" in str(br).lower():
                    return target_msg_id
                logger.warning(f"Could not edit pinned dashboard {target_msg_id}: {br}")
            except Exception as edit_err:
                logger.warning(f"Could not edit pinned dashboard {target_msg_id}: {edit_err}")

        # If no target_msg_id or edit failed - create and pin new dashboard
        sent = await bot.send_rich_message(
            chat_id=chat_id,
            message_thread_id=topic_id,
            rich_message=InputRichMessage(html=rich_html)
        )
        try:
            await bot.pin_chat_message(chat_id=chat_id, message_id=sent.message_id, disable_notification=True)
        except Exception as pin_err:
            logger.warning(f"Could not pin dashboard message {sent.message_id}: {pin_err}")

        await save_topic_meta(chat_id, topic_id, sent.message_id, topic_name)
        return sent.message_id
    except Exception as e:
        logger.error(f"Error in refresh_topic_dashboard for topic {topic_id}: {e}")
        return None

@router.message(F.forum_topic_created)
async def on_forum_topic_created(message: types.Message):
    topic_info = message.forum_topic_created
    topic_name = topic_info.name if topic_info else "New topic"
    thread_id = message.message_thread_id or message.message_id

    try:
        rich_html = format_dashboard_rich(topic_name=topic_name, topic_id=thread_id, topics=[])
        sent = await message.bot.send_rich_message(
            chat_id=message.chat.id,
            message_thread_id=thread_id,
            rich_message=InputRichMessage(html=rich_html)
        )
        try:
            await message.bot.pin_chat_message(
                chat_id=message.chat.id,
                message_id=sent.message_id,
                disable_notification=True
            )
        except Exception as pin_err:
            logger.warning(f"Could not pin topic dashboard in {thread_id}: {pin_err}")

        await save_topic_meta(message.chat.id, thread_id, sent.message_id, topic_name)
    except Exception as e:
        logger.error(f"Failed to setup topic rich dashboard on create: {e}")

@router.message(F.forum_topic_edited)
async def on_forum_topic_edited(message: types.Message):
    topic_info = message.forum_topic_edited
    if topic_info and topic_info.name:
        thread_id = message.message_thread_id or message.message_id
        await save_topic_meta(message.chat.id, thread_id, 0, topic_info.name)
        await refresh_topic_dashboard(message.bot, message.chat.id, thread_id, fallback_topic_name=topic_info.name)

@router.message(F.forum_topic_closed)
async def on_forum_topic_closed(message: types.Message):
    """
    Handles forum topic closure.
    If the bot is an administrator with `can_manage_topics` (or chat owner),
    Telegram allows it to continue sending messages into closed topics.
    In that case, we keep post delivery active (read-only feed pattern).
    Otherwise, we pause post collection.
    """
    thread_id = message.message_thread_id
    if not thread_id:
        return

    try:
        member = await message.bot.get_chat_member(message.chat.id, message.bot.id)
        if member.status == "creator" or (
            member.status == "administrator" and getattr(member, "can_manage_topics", False)
        ):
            logger.info(
                f"Topic {thread_id} closed in chat {message.chat.id}, but bot has can_manage_topics admin rights. "
                f"Keeping post delivery active for read-only feed"
            )
            return
    except Exception as e:
        logger.warning(f"Could not verify bot permissions on forum_topic_closed in chat {message.chat.id}: {e}")

    logger.info(f"Topic {thread_id} was closed in chat {message.chat.id} and bot lacks admin rights. Pausing post collection")
    await set_topic_pause(message.chat.id, thread_id, is_paused=True)
    await refresh_topic_dashboard(message.bot, message.chat.id, thread_id)

@router.message(F.forum_topic_reopened)
async def on_forum_topic_reopened(message: types.Message):
    """Automatically resumes post collection when a forum topic is reopened"""
    thread_id = message.message_thread_id
    if thread_id:
        logger.info(f"Topic {thread_id} was reopened in chat {message.chat.id}. Resuming post collection")
        await set_topic_pause(message.chat.id, thread_id, is_paused=False)
        await refresh_topic_dashboard(message.bot, message.chat.id, thread_id)

@router.message(F.pinned_message)
async def on_pinned_message(message: types.Message):
    """Automatically deletes the service message notifying that a message was pinned"""
    try:
        await message.delete()
    except Exception as e:
        logger.warning(f"Could not delete pin service message: {e}")

@router.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    args = (message.text or "").split()
    if len(args) > 1 and args[1] == "settings":
        from bot.settings import cmd_settings
        await cmd_settings(message, state)
        return

    text = (
        "<b>Booru Downloader (Telegram Bot)</b>\n\n"
        "Welcome! I am an automated bot that monitors and downloads artwork from popular Booru platforms into Telegram forum topics\n\n"
        "To view the list of available commands, site abbreviations, and tag syntax, send <b>/help</b>"
    )
    await message.reply(text, parse_mode="HTML")

@router.message(Command("help"))
async def cmd_help(message: types.Message):
    try:
        rich_html = format_help_rich()
        await message.bot.send_rich_message(
            chat_id=message.chat.id,
            message_thread_id=message.message_thread_id,
            rich_message=InputRichMessage(html=rich_html),
            reply_parameters=ReplyParameters(message_id=message.message_id)
        )
    except Exception as e:
        logger.warning(f"Failed to send rich help message, falling back to standard HTML: {e}")
        text = format_help_text()
        await message.reply(text, parse_mode="HTML")

SITE_NAMES = {
    "rx": "Rule34.xxx",
    "en": "e621.net",
    "rp": "Paheal",
    "nz": "Nozomi.la",
    "gb": "Gelbooru",
}

async def run_single_site_diagnostic(site: str, tags: str) -> dict:
    """
    Runs diagnostic checks for a single platform:
    1. Validates API credentials if required.
    2. Measures API query response latency and fetches 1 post.
    3. Measures CDN download latency for the sample chunk.
    """
    name = SITE_NAMES.get(site, site.upper())
    if site == "gb" and not (config.GELBOORU_API_KEY and config.GELBOORU_USER_ID):
        return {
            "site": site,
            "name": name,
            "api_time": None,
            "cdn_time": None,
            "post_id": None,
            "status": "FAIL",
            "details": "Auth missing",
            "error_hint": "Set GELBOORU_API_KEY & User ID in /settings",
        }

    from sites import get_scraper
    from sites.nz import NozomiResolver

    t0 = time.monotonic()
    try:
        scraper = get_scraper(site)
        posts = await scraper.fetch_page(tags, page=0, limit=1)
        api_time = time.monotonic() - t0
    except (QuerySyntaxError, UnsupportedSiteFilterError) as qerr:
        return {
            "site": site,
            "name": name,
            "api_time": None,
            "cdn_time": None,
            "post_id": None,
            "status": "WARN",
            "details": "Unsupported query",
            "error_hint": html.escape(str(qerr)),
        }
    except Exception as e:
        return {
            "site": site,
            "name": name,
            "api_time": time.monotonic() - t0,
            "cdn_time": None,
            "post_id": None,
            "status": "FAIL",
            "details": "API Exception",
            "error_hint": str(e),
        }

    if posts is None:
        return {
            "site": site,
            "name": name,
            "api_time": api_time,
            "cdn_time": None,
            "post_id": None,
            "status": "FAIL",
            "details": "API Error (429/500)",
            "error_hint": "Rate limited or server error",
        }

    if len(posts) == 0:
        return {
            "site": site,
            "name": name,
            "api_time": api_time,
            "cdn_time": None,
            "post_id": None,
            "status": "WARN",
            "details": "0 posts found",
            "error_hint": f"Tag '{tags}' returned 0 posts",
        }

    post = posts[0]
    headers = {}
    connector = None
    if site == "nz":
        headers["Referer"] = "https://nozomi.la/"
        connector = aiohttp.TCPConnector(resolver=NozomiResolver())
    elif site == "gb":
        headers["Referer"] = "https://gelbooru.com/"

    url = post.preview_url if post.file_ext in ("mp4", "webm") and post.preview_url else post.file_url
    t1 = time.monotonic()
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(connector=connector, headers=headers) as s:
            async with s.get(url, timeout=timeout) as resp:
                cdn_time = time.monotonic() - t1
                if resp.status == 200:
                    chunk = await resp.content.read(1024 * 64)
                    return {
                        "site": site,
                        "name": name,
                        "api_time": api_time,
                        "cdn_time": cdn_time,
                        "post_id": post.remote_id,
                        "status": "PASS",
                        "details": f"OK (#{post.remote_id})",
                        "error_hint": None,
                    }
                else:
                    return {
                        "site": site,
                        "name": name,
                        "api_time": api_time,
                        "cdn_time": cdn_time,
                        "post_id": post.remote_id,
                        "status": "FAIL",
                        "details": f"CDN HTTP {resp.status}",
                        "error_hint": f"CDN download failed: HTTP {resp.status}",
                    }
    except Exception as e:
        return {
            "site": site,
            "name": name,
            "api_time": api_time,
            "cdn_time": time.monotonic() - t1,
            "post_id": post.remote_id,
            "status": "FAIL",
            "details": "CDN Error",
            "error_hint": str(e),
        }

@router.message(Command("test", "test_all", "test_gb"))
async def cmd_test(message: types.Message):
    """
    Live diagnostic test:
    - /test, /test all [tag], /test_all [tag]: queries all 5 platforms concurrently and sends a rich table.
    - /test <site> [tag] (e.g. /test gb frieren, /test rx rukia): tests a single site and sends the downloaded media.
    """
    if not await is_authorized(message):
        await message.reply("You do not have permission to run tests")
        return

    text_parts = (message.text or "").split(maxsplit=2)
    cmd_name = text_parts[0].lstrip("/").split("@")[0].lower()

    is_unified = False
    single_site = None
    tags = "frieren"

    if cmd_name == "test_all":
        is_unified = True
        if len(text_parts) > 1:
            tags = (message.text or "").split(maxsplit=1)[1].strip()
    elif cmd_name == "test_gb":
        single_site = "gb"
        if len(text_parts) > 1:
            tags = (message.text or "").split(maxsplit=1)[1].strip()
    else:
        # /test command
        if len(text_parts) == 1:
            is_unified = True
            tags = "frieren"
        else:
            first_arg = text_parts[1].lower().strip()
            if first_arg == "all":
                is_unified = True
                if len(text_parts) > 2:
                    tags = text_parts[2].strip()
            elif first_arg in SUPPORTED_SITES:
                single_site = first_arg
                if len(text_parts) > 2:
                    tags = text_parts[2].strip()
            else:
                # User ran /test <tags>, e.g. /test frieren
                is_unified = True
                tags = (message.text or "").split(maxsplit=1)[1].strip()

    # --- UNIFIED MULTI-PLATFORM TEST ---
    if is_unified:
        status_msg = await message.reply(
            f"<b>Running diagnostics across all 5 platforms...</b>\n"
            f"• <b>Tag:</b> <code>{tags}</code>\n"
            f"• Checking API endpoints, credentials &amp; CDN chunk downloads...",
            parse_mode="HTML"
        )
        try:
            tasks = [run_single_site_diagnostic(s, tags) for s in SUPPORTED_SITES]
            results = await asyncio.gather(*tasks)
            rich_html = format_test_results_rich(results, tags)

            try:
                await message.bot.send_rich_message(
                    chat_id=message.chat.id,
                    message_thread_id=message.message_thread_id,
                    rich_message=InputRichMessage(html=rich_html),
                    reply_parameters=ReplyParameters(message_id=message.message_id)
                )
                try:
                    await status_msg.delete()
                except Exception:
                    pass
            except Exception as rich_err:
                logger.warning(f"Failed to send rich test table, falling back to ASCII: {rich_err}")
                text_table = format_test_results_text(results, tags)
                await status_msg.edit_text(text_table, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Error during unified test: {e}", exc_info=True)
            await status_msg.edit_text(f"<b>Unified Test Error:</b> <code>{e}</code>", parse_mode="HTML")
        return

    # --- SINGLE SITE TEST (WITH PHOTO / DOCUMENT DELIVERY) ---
    site = single_site
    status_msg = await message.reply(
        f"<b>Testing {site.upper()}...</b>\nConnecting to API and searching for <code>{tags}</code>...",
        parse_mode="HTML"
    )

    try:
        from sites import get_scraper
        scraper = get_scraper(site)
    except Exception as e:
        await status_msg.edit_text(f"<b>Error:</b> Unknown site <code>{site}</code>: {e}", parse_mode="HTML")
        return

    # Check Gelbooru credentials
    if site == "gb" and not (config.GELBOORU_API_KEY and config.GELBOORU_USER_ID):
        await status_msg.edit_text(
            "<b>Gelbooru Test Failed:</b>\n"
            "<code>GELBOORU_API_KEY</code> and <code>GELBOORU_USER_ID</code> are not configured.\n"
            "Open <code>/settings</code> -> Gelbooru Auth to configure them.",
            parse_mode="HTML"
        )
        return

    start_time = time.monotonic()
    try:
        items = await scraper.fetch_page(tags, page=0, limit=1)
    except (QuerySyntaxError, UnsupportedSiteFilterError) as qerr:
        await status_msg.edit_text(
            f"<b>{site.upper()} Query Error:</b>\n<code>{html.escape(str(qerr))}</code>",
            parse_mode="HTML"
        )
        return
    except Exception as e:
        await status_msg.edit_text(
            f"<b>{site.upper()} API Error:</b>\n<code>{e}</code>",
            parse_mode="HTML"
        )
        return

    elapsed = time.monotonic() - start_time

    if items is None:
        await status_msg.edit_text(
            f"<b>{site.upper()} Test Failed:</b>\n"
            f"Scraper returned <code>None</code> (HTTP Error / Authentication failure / Rate limit).\n"
            f"Check credentials or logs.",
            parse_mode="HTML"
        )
        return

    if len(items) == 0:
        await status_msg.edit_text(
            f"<b>{site.upper()} Test (0 posts found):</b>\n"
            f"• <b>API Response:</b> <code>200 OK</code> ({elapsed:.2f}s)\n"
            f"• <b>Tags:</b> <code>{tags}</code>\n"
            f"API connection works, but no posts match this tag on {site.upper()}.\n"
            f"<i>Tip: Check tag spelling (e.g. for Gelbooru use <code>kuchiki_rukia</code> instead of <code>rukia_kuchiki</code>).</i>",
            parse_mode="HTML"
        )
        return

    post = items[0]
    await status_msg.edit_text(
        f"<b>{site.upper()} API OK ({elapsed:.2f}s)</b>\n"
        f"Found post <code>#{post.remote_id}</code>. Downloading test file...",
        parse_mode="HTML"
    )

    ext = post.file_ext or "jpg"
    temp_file = config.TMP_DIR / f"test_{site}_{post.remote_id}.{ext}"

    try:
        headers = {}
        connector = None
        if site == "nz":
            headers["Referer"] = "https://nozomi.la/"
            from sites.nz import NozomiResolver
            connector = aiohttp.TCPConnector(resolver=NozomiResolver())
        elif site == "gb":
            headers["Referer"] = "https://gelbooru.com/"

        timeout = aiohttp.ClientTimeout(total=45)
        async with aiohttp.ClientSession(connector=connector, headers=headers, timeout=timeout) as s:
            async with s.get(post.file_url, timeout=timeout) as resp:
                if resp.status != 200:
                    await status_msg.edit_text(
                        f"<b>Download Failed:</b> HTTP {resp.status} for URL <code>{post.file_url}</code>",
                        parse_mode="HTML"
                    )
                    return
                content = await resp.read()
                temp_file.write_bytes(content)

        file_size_mb = len(content) / (1024 * 1024)
        caption = (
            f"<b>{site.upper()} Download Test Passed</b>\n"
            f"• <b>API Latency:</b> <code>{elapsed:.2f}s</code>\n"
            f"• <b>Post ID:</b> <code>#{post.remote_id}</code>\n"
            f"• <b>File Size:</b> <code>{file_size_mb:.2f} MB</code>\n"
            f"• <b>Tags:</b> <code>{tags}</code>\n"
            f"• <b>Source:</b> <a href='{post.source_url}'>View on {site.upper()}</a>"
        )

        input_file = FSInputFile(str(temp_file))
        if ext.lower() in ("jpg", "jpeg", "png", "webp") and file_size_mb <= 10:
            await message.reply_photo(
                photo=input_file,
                caption=caption,
                parse_mode="HTML"
            )
        else:
            await message.reply_document(
                document=input_file,
                caption=caption,
                parse_mode="HTML"
            )

        try:
            await status_msg.delete()
        except Exception:
            pass

    except Exception as e:
        await status_msg.edit_text(f"<b>Download/Send Error:</b> <code>{e}</code>", parse_mode="HTML")
    finally:
        try:
            if temp_file.exists():
                temp_file.unlink()
        except Exception:
            pass

@router.message(Command("follow"))
async def cmd_follow(message: types.Message):
    if not await is_authorized(message):
        await message.reply("You do not have permission to configure the bot")
        return

    topic_id = message.message_thread_id
    if not topic_id:
        await message.reply("This command must be called <b>inside a forum topic</b>", parse_mode="HTML")
        return

    args = (message.text or "").split(maxsplit=2)
    if len(args) < 2:
        await message.reply(
            "<b>Usage:</b>\n<code>/follow &lt;rx|en|rp|nz|gb|all&gt; &lt;tags&gt;</code>\n\n"
            "Examples:\n"
            "• All sites: <code>/follow all frieren</code>\n"
            "• From Gelbooru: <code>/follow gb frieren</code>\n"
            "• From Nozomi.la: <code>/follow nz frieren</code>\n"
            "• Logical OR: <code>/follow all frieren | frieren_(sousou_no_frieren)</code>\n"
            "• Exclude tag: <code>/follow rx frieren -animated</code>\n"
            "• Full guide: <code>/help</code>",
            parse_mode="HTML"
        )
        return

    first_arg = args[1].lower().strip()
    sites_to_add = []
    
    if first_arg in ("all", "both"):
        sites_to_add = list(SUPPORTED_SITES)
        tags = args[2].strip() if len(args) > 2 else ""
    elif "," in first_arg:
        sites_to_add = [s.strip() for s in first_arg.split(",") if s.strip() in SUPPORTED_SITES]
        tags = args[2].strip() if len(args) > 2 else ""
    elif first_arg in SUPPORTED_SITES:
        sites_to_add = [first_arg]
        tags = args[2].strip() if len(args) > 2 else ""
    else:
        # Default to 'rx' if site omitted
        sites_to_add = ["rx"]
        tags = " ".join(args[1:]).strip()

    if not tags:
        await message.reply("Please specify at least one tag to search", parse_mode="HTML")
        return

    # Validate unified boolean query syntax before touching sites or DB
    try:
        parse_query_to_dnf(tags)
    except QuerySyntaxError as qerr:
        await message.reply(
            f"<b>Invalid tag query syntax:</b>\n<code>{html.escape(str(qerr))}</code>\n\n"
            "<b>Syntax rules:</b>\n"
            "• <code>space</code> = AND, <code>|</code> = OR, <code>-</code> = NOT, <code>(...)</code> = group\n"
            "• Negating a group: <code>-(animated | ai_generated)</code>\n"
            "• Every branch needs at least one positive tag\n"
            "• Precedence: <code>NOT &gt; AND &gt; OR</code>",
            parse_mode="HTML"
        )
        return

    # Check if Gelbooru is requested without required API credentials
    gb_warning = ""
    if "gb" in sites_to_add and not (config.GELBOORU_API_KEY and config.GELBOORU_USER_ID):
        if sites_to_add == ["gb"]:
            await message.reply(
                "<b>Gelbooru API credentials are required</b>\n\n"
                "Gelbooru restricts access to its API without authentication (returns 401 Unauthorized)\n"
                "To use Gelbooru, configure <code>GELBOORU_USER_ID</code> and <code>GELBOORU_API_KEY</code> via <b>/settings</b> or in <code>.env</code>\n"
                "<i>You can generate a free API key in your Gelbooru account (Options -> My Account / API).</i>",
                parse_mode="HTML"
            )
            return
        else:
            sites_to_add.remove("gb")
            gb_warning = "\n\n<i>Gelbooru was skipped because GELBOORU_USER_ID and GELBOORU_API_KEY are not configured. You can add them in /settings.</i>"

    # Variant A: filter out sites that do not support the query's meta-filters/wildcards and warn the user
    supported_sites: list[str] = []
    skipped_reasons: list[str] = []
    for site in sites_to_add:
        try:
            compile_query_for_site(tags, site)
            supported_sites.append(site)
        except UnsupportedSiteFilterError as uerr:
            skipped_reasons.append(f"• <b>{site.upper()}:</b> {html.escape(uerr.reason)}")

    if not supported_sites:
        reasons_text = "\n".join(skipped_reasons)
        await message.reply(
            f"<b>Query cannot be used on the selected site(s):</b>\n{reasons_text}\n\n"
            "<i>Remove unsupported filters (e.g. <code>rating:</code>, <code>score:</code>, <code>*</code>) "
            "or choose a platform that supports them (<code>rx</code>, <code>en</code>, <code>gb</code>).</i>",
            parse_mode="HTML"
        )
        return

    filter_warning = ""
    if skipped_reasons:
        filter_warning = (
            "\n\n<b>Skipped unsupported sites:</b>\n"
            + "\n".join(skipped_reasons)
        )

    for site in supported_sites:
        await add_or_update_topic(
            chat_id=message.chat.id,
            topic_id=topic_id,
            site=site,
            tags=tags
        )

    sites_str = ", ".join(s.upper() for s in supported_sites)
    await message.reply(
        f"<b>Topic linked successfully!</b>\n\n"
        f"• <b>Sites:</b> <code>{sites_str}</code>\n"
        f"• <b>Tags:</b> <code>{html.escape(tags)}</code>\n\n"
        f"<i>Collector started archiving posts. Posts will be delivered chronologically from oldest to newest with safe rate limits.</i>"
        f"{gb_warning}{filter_warning}",
        parse_mode="HTML"
    )
    # Refresh/create pinned rich dashboard
    await refresh_topic_dashboard(message.bot, message.chat.id, topic_id)
    # Ensure the /follow command message itself is never pinned
    try:
        await message.bot.unpin_chat_message(chat_id=message.chat.id, message_id=message.message_id)
    except Exception:
        pass

@router.message(Command("status"))
async def cmd_status(message: types.Message):
    topic_id = message.message_thread_id
    if not topic_id:
        await message.reply("This command must be called <b>inside a forum topic</b>", parse_mode="HTML")
        return

    topics = await get_topics_for_thread(message.chat.id, topic_id)
    if not topics:
        await message.reply("This topic is not monitored. Use <code>/follow</code>", parse_mode="HTML")
        return

    stats = await get_topic_stats(message.chat.id, topic_id)
    text = format_status(topics=topics, stats=stats)
    await message.reply(text, parse_mode="HTML")

@router.message(Command("pause"))
async def cmd_pause(message: types.Message):
    if not await is_authorized(message):
        await message.reply("You do not have permission to configure the bot")
        return

    topic_id = message.message_thread_id
    if not topic_id:
        await message.reply("This command must be called inside a forum topic", parse_mode="HTML")
        return

    args = (message.text or "").split()
    target_site = args[1].lower() if len(args) > 1 and args[1].lower() in SUPPORTED_SITES else None

    await set_topic_pause(message.chat.id, topic_id, is_paused=True, site=target_site)
    target_text = f"for <code>{target_site.upper()}</code>" if target_site else "for all sources"
    await message.reply(f"Post delivery to this topic {target_text} is <b>paused</b>", parse_mode="HTML")
    await refresh_topic_dashboard(message.bot, message.chat.id, topic_id)

@router.message(Command("resume"))
async def cmd_resume(message: types.Message):
    if not await is_authorized(message):
        await message.reply("You do not have permission to configure the bot")
        return

    topic_id = message.message_thread_id
    if not topic_id:
        await message.reply("This command must be called inside a forum topic", parse_mode="HTML")
        return

    args = (message.text or "").split()
    target_site = args[1].lower() if len(args) > 1 and args[1].lower() in SUPPORTED_SITES else None

    await set_topic_pause(message.chat.id, topic_id, is_paused=False, site=target_site)
    target_text = f"for <code>{target_site.upper()}</code>" if target_site else "for all sources"
    await message.reply(f"Post delivery to this topic {target_text} has been <b>resumed</b>", parse_mode="HTML")
    await refresh_topic_dashboard(message.bot, message.chat.id, topic_id)

@router.message(Command("refetch", "backfill"))
async def cmd_refetch(message: types.Message):
    if not await is_authorized(message):
        await message.reply("You do not have permission to configure the bot")
        return

    topic_id = message.message_thread_id
    if not topic_id:
        await message.reply("This command must be called inside a forum topic", parse_mode="HTML")
        return

    topics = await get_topics_for_thread(message.chat.id, topic_id)
    if not topics:
        await message.reply("This topic is not monitored. Use <code>/follow</code>", parse_mode="HTML")
        return

    args = (message.text or "").split()
    target_site = args[1].lower() if len(args) > 1 and args[1].lower() in SUPPORTED_SITES else None

    await resume_topic_backfill(message.chat.id, topic_id, site=target_site)
    target_text = f"for <code>{target_site.upper()}</code>" if target_site else "for all sources"
    await message.reply(
        f"Archive backfill {target_text} has been <b>resumed</b>.\n"
        f"<i>The collector will continue downloading older posts from where it previously stopped down to the start of the archive.</i>",
        parse_mode="HTML"
    )
    await refresh_topic_dashboard(message.bot, message.chat.id, topic_id)

@router.message(Command("unfollow"))
async def cmd_unfollow(message: types.Message):
    if not await is_authorized(message):
        await message.reply("You do not have permission to configure the bot")
        return

    topic_id = message.message_thread_id
    args = (message.text or "").split()

    if topic_id:
        target_site = args[1].lower() if len(args) > 1 and args[1].lower() in SUPPORTED_SITES else None
        await delete_topic(message.chat.id, topic_id, site=target_site, purge_meta=False)
        target_text = f"for <code>{target_site.upper()}</code>" if target_site else "for all sources"
        await message.reply(f"Monitoring for this topic {target_text} has been <b>stopped</b>", parse_mode="HTML")
        await refresh_topic_dashboard(message.bot, message.chat.id, topic_id)
        return

    # Called outside a forum topic (in General / main chat):
    # Support: /unfollow <topic_id> [site]
    if len(args) > 1 and args[1].isdigit():
        target_tid = int(args[1])
        target_site = args[2].lower() if len(args) > 2 and args[2].lower() in SUPPORTED_SITES else None
        await delete_topic(message.chat.id, target_tid, site=target_site, purge_meta=True)
        target_text = f"for <code>{target_site.upper()}</code>" if target_site else "for all sources"
        await message.reply(f"Monitoring for topic #{target_tid} {target_text} has been <b>stopped & purged</b>", parse_mode="HTML")
        return

    # Show list of active topics in this chat so admin can easily remove any orphaned topic:
    from database import get_all_active_topics
    all_act = await get_all_active_topics()
    chat_topics = [t for t in all_act if t.chat_id == message.chat.id]
    if not chat_topics:
        await message.reply("No active topics monitored in this chat.")
        return

    by_topic = {}
    for t in chat_topics:
        by_topic.setdefault(t.topic_id, []).append(t)

    lines = [
        "<b>Active Monitored Topics:</b>\n"
        "<i>To stop/unfollow a topic from General, specify its ID:</i> <code>/unfollow &lt;topic_id&gt;</code>\n"
    ]
    for tid, tlist in by_topic.items():
        sites_str = ", ".join(t.site.upper() for t in tlist)
        tags_str = tlist[0].tags
        lines.append(f"• <b>Topic #{tid}</b> (<code>{sites_str}</code>): <code>{tags_str}</code>")
        lines.append(f"  -> <code>/unfollow {tid}</code>\n")

    await message.reply("\n".join(lines), parse_mode="HTML")

@router.message(Command("clear"))
async def cmd_clear(message: types.Message):
    if not await is_authorized(message):
        await message.reply("You do not have permission to configure the bot")
        return

    topic_id = message.message_thread_id
    if not topic_id:
        await message.reply("This command must be called inside a forum topic", parse_mode="HTML")
        return

    args = (message.text or "").split()
    target_site = args[1].lower() if len(args) > 1 and args[1].lower() in SUPPORTED_SITES else None

    count = await clear_topic_queue(message.chat.id, topic_id, site=target_site)
    target_text = f"for <code>{target_site.upper()}</code>" if target_site else "for all sources"
    await message.reply(f"Pending queue {target_text} has been <b>cleared</b> (removed: {count})", parse_mode="HTML")

# ---------------- TOPIC PINNED DASHBOARD BUTTONS ----------------

@router.callback_query(F.data.startswith("dash:toggle:"))
async def cb_dashboard_toggle(callback: types.CallbackQuery):
    if not await is_user_admin(callback.message.chat, callback.from_user.id):
        await callback.answer("Only administrators can manage the topic", show_alert=True)
        return

    try:
        topic_id = int(callback.data.split(":")[-1])
        chat_id = callback.message.chat.id

        topics = await get_topics_for_thread(chat_id, topic_id)
        if not topics:
            await callback.answer("Topic is not configured yet. Use /follow command", show_alert=True)
            return

        currently_paused = any(t.is_paused for t in topics)
        new_state = not currently_paused
        await set_topic_pause(chat_id, topic_id, is_paused=new_state)

        alert_msg = "Topic paused" if new_state else "Topic resumed"
        await callback.answer(alert_msg)

        await refresh_topic_dashboard(
            bot=callback.bot,
            chat_id=chat_id,
            topic_id=topic_id,
            message_id=callback.message.message_id
        )
    except Exception as e:
        logger.error(f"Error toggling topic pause in dashboard: {e}")
        try:
            await callback.answer("Error updating topic state")
        except Exception:
            pass

@router.callback_query(F.data.startswith("dash:status:"))
async def cb_dashboard_status(callback: types.CallbackQuery):
    try:
        topic_id = int(callback.data.split(":")[-1])
        chat_id = callback.message.chat.id

        topics = await get_topics_for_thread(chat_id, topic_id)
        if not topics:
            await callback.answer("Post collection has not started in this topic\nUse /follow to begin", show_alert=True)
            return

        stats = await get_topic_stats(chat_id, topic_id)
        is_paused = any(t.is_paused for t in topics)
        backfill_done = all(t.backfill_completed for t in topics)

        alert_text = format_ephemeral_status(stats, is_paused=is_paused, backfill_done=backfill_done)

        # If fits within Telegram alert modal limit (<= 200 characters), show native alert
        if len(alert_text) <= 200:
            await callback.answer(text=alert_text, show_alert=True)
            return

        # Fallback to ephemeral rich message if text exceeds 200 characters
        await callback.answer()
        status_html = format_ephemeral_status_rich(stats, is_paused=is_paused, backfill_done=backfill_done)
        try:
            await callback.bot.send_rich_message(
                chat_id=chat_id,
                message_thread_id=topic_id,
                rich_message=InputRichMessage(html=status_html),
                ephemeral_message_parameters=EphemeralMessageParameters(
                    receiver_user_id=callback.from_user.id,
                    callback_query_id=callback.id
                )
            )
        except Exception as eph_err:
            logger.warning(f"Could not send ephemeral rich message: {eph_err}")
            await callback.bot.send_message(
                chat_id=chat_id,
                message_thread_id=topic_id,
                text=alert_text,
                ephemeral_message_parameters=EphemeralMessageParameters(
                    receiver_user_id=callback.from_user.id,
                    callback_query_id=callback.id
                )
            )
    except Exception as e:
        logger.error(f"Error displaying ephemeral status: {e}")
        try:
            await callback.answer("Could not load topic status", show_alert=True)
        except Exception:
            pass

@router.callback_query(F.data.startswith("del_dupe:"))
async def cb_delete_duplicate(callback: types.CallbackQuery):
    if not await is_authorized(callback):
        await callback.answer("Only admins can manage duplicates", show_alert=True)
        return

    try:
        post_id = int(callback.data.split(":", 1)[1])
    except Exception:
        await callback.answer("Invalid post ID", show_alert=True)
        return

    post = await get_post_by_id(post_id)
    if not post:
        await callback.answer("Post not found in database", show_alert=True)
        return

    msg = callback.message
    chat_id = msg.chat.id
    this_msg_id = msg.message_id

    # 1. Fetch all linked duplicate posts BEFORE deleting
    linked_posts = await get_linked_duplicate_posts(post_id)

    # 2. Delete message from Telegram (with fallback for messages >48h)
    deleted_from_tg = False
    try:
        await callback.bot.delete_message(chat_id=chat_id, message_id=this_msg_id)
        deleted_from_tg = True
    except Exception as e:
        logger.warning(f"Could not delete message #{this_msg_id}: {e}")

    if not deleted_from_tg:
        try:
            placeholder_bytes = get_deleted_placeholder_bytes()
            media = InputMediaPhoto(
                media=BufferedInputFile(placeholder_bytes, filename="deleted.png"),
                caption="<b>DELETED</b>",
                parse_mode="HTML"
            )
            await callback.bot.edit_message_media(
                chat_id=chat_id,
                message_id=this_msg_id,
                media=media,
                reply_markup=None
            )
            await update_post_caption(post_id, "<b>DELETED</b>")
        except Exception as e_media:
            logger.warning(f"Could not edit media for post #{post_id} (#{this_msg_id}): {e_media}")
            try:
                await callback.bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=this_msg_id,
                    caption="<b>DELETED</b>",
                    parse_mode="HTML",
                    reply_markup=None
                )
                await update_post_caption(post_id, "<b>DELETED</b>")
            except Exception as e_cap:
                logger.warning(f"Could not edit caption for post #{post_id} (#{this_msg_id}): {e_cap}")
                try:
                    await callback.bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=this_msg_id,
                        reply_markup=None
                    )
                except Exception:
                    pass

    # 3. Mark post as deleted in DB and unlink
    await mark_post_status(post_id, "deleted")
    await unlink_duplicate_post(post_id)

    # 4. Remove connections from post_duplicates and captions of all remaining linked posts
    for lp in linked_posts:
        l_id = lp["id"]
        l_msg_id = lp["tg_message_id"]
        l_caption = lp.get("caption") or ""

        await remove_duplicate_pair(post_id, l_id)

        if l_msg_id and l_caption:
            cleaned_caption, is_empty = remove_duplicate_from_caption(l_caption, this_msg_id)
            remaining_dups = await count_duplicate_links_for_post(l_id)
            if remaining_dups == 0:
                is_empty = True
                cleaned_caption = strip_all_duplicates_from_caption(cleaned_caption)

            new_kb = None if is_empty else get_duplicate_kb(l_id)
            try:
                await callback.bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=l_msg_id,
                    caption=cleaned_caption,
                    parse_mode="HTML",
                    reply_markup=new_kb
                )
                await update_post_caption(l_id, cleaned_caption)
                if is_empty:
                    await unlink_duplicate_post(l_id)
            except Exception as e:
                logger.warning(f"Could not update linked post #{l_id} caption after deletion: {e}")

    try:
        if deleted_from_tg:
            await callback.answer("Duplicate message deleted")
        else:
            await callback.answer("Replaced with DELETED placeholder (older than 48h)")
    except Exception:
        pass


@router.callback_query(F.data.startswith("not_dupe:"))
async def cb_not_duplicate(callback: types.CallbackQuery):
    if not await is_authorized(callback):
        await callback.answer("Only admins can manage duplicates", show_alert=True)
        return

    try:
        post_id = int(callback.data.split(":", 1)[1])
    except Exception:
        await callback.answer("Invalid post ID", show_alert=True)
        return

    post = await get_post_by_id(post_id)
    if not post:
        await callback.answer("Post not found in database", show_alert=True)
        return

    msg = callback.message
    chat_id = msg.chat.id
    this_msg_id = msg.message_id

    # 1. Fetch all linked posts in the duplicate cluster BEFORE unlinking
    linked_posts = await get_linked_duplicate_posts(post_id)

    # 2. Clean this message caption (using DB HTML caption or html_text) and remove keyboard
    this_caption = post.get("caption") or getattr(msg, "html_text", None) or msg.caption or ""
    cleaned_this = strip_all_duplicates_from_caption(this_caption)
    try:
        await callback.bot.edit_message_caption(
            chat_id=chat_id,
            message_id=this_msg_id,
            caption=cleaned_this,
            parse_mode="HTML",
            reply_markup=None
        )
        await update_post_caption(post_id, cleaned_this)
    except Exception as e:
        logger.warning(f"Could not update post #{post_id} caption on not_dupe: {e}")

    await unlink_duplicate_post(post_id)

    # 3. For each linked post:
    # - Whitelist against post_id so they never match as duplicates again
    # - Remove connection from post_duplicates
    # - Remove this_msg_id link from linked post's caption
    for lp in linked_posts:
        l_id = lp["id"]
        l_msg_id = lp["tg_message_id"]
        l_caption = lp.get("caption") or ""

        await add_duplicate_whitelist_pair(post_id, l_id)
        await remove_duplicate_pair(post_id, l_id)

        if l_msg_id and l_caption:
            cleaned_caption, is_empty = remove_duplicate_from_caption(l_caption, this_msg_id)
            remaining_dups = await count_duplicate_links_for_post(l_id)
            if remaining_dups == 0:
                is_empty = True
                cleaned_caption = strip_all_duplicates_from_caption(cleaned_caption)

            new_kb = None if is_empty else get_duplicate_kb(l_id)
            try:
                await callback.bot.edit_message_caption(
                    chat_id=chat_id,
                    message_id=l_msg_id,
                    caption=cleaned_caption,
                    parse_mode="HTML",
                    reply_markup=new_kb
                )
                await update_post_caption(l_id, cleaned_caption)
                if is_empty:
                    await unlink_duplicate_post(l_id)
            except Exception as e:
                logger.warning(f"Could not update linked post #{l_id} caption on not_dupe: {e}")

    await callback.answer("Marked as not a duplicate")
