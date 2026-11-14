#!/usr/bin/env python3
import asyncio
import logging
import sys
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiosqlite
import imagehash
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter, TelegramAPIError

import config
from config import BOT_TOKEN, DB_PATH
import database
from database import (
    init_db,
    add_duplicate_pair,
    get_duplicate_whitelist_for_post,
    update_post_caption,
)
from bot.ui import (
    strip_all_duplicates_from_caption,
    get_duplicate_kb,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("recalc")

async def recalculate(chat_id: int = -1004333591078, topic_id: int = 6003, dry_run: bool = True):
    logger.info(f"Starting duplicate recalculation for chat {chat_id}, topic {topic_id} (dry_run={dry_run})...")
    await init_db()

    clean_chat_id = str(abs(chat_id))[3:] if str(chat_id).startswith("-100") else str(abs(chat_id))

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        # 1. Fetch all uploaded posts for this topic
        async with db.execute("""
            SELECT p.id, p.site, p.remote_id, p.tg_message_id, p.md5, p.phash, p.caption
            FROM posts p
            JOIN topics t ON p.topic_id = t.id
            WHERE t.chat_id = ? AND t.topic_id = ? AND p.status = 'uploaded' AND p.tg_message_id > 0
            ORDER BY p.id ASC
        """, (chat_id, topic_id)) as cur:
            posts = [dict(r) for r in await cur.fetchall()]

    logger.info(f"Loaded {len(posts)} uploaded posts in topic {topic_id}.")

    # Build pHash integer cache (native ints, zero NumPy allocations)
    phash_cache: dict[int, int] = {}
    for p in posts:
        ph = p.get("phash")
        if ph:
            try:
                phash_cache[p["id"]] = int(ph, 16)
            except Exception:
                pass

    # 2. Match all pairs
    pair_count = 0
    # Map post_id -> set of partner post_ids
    duplicate_graph: dict[int, set[int]] = {p["id"]: set() for p in posts}
    post_map = {p["id"]: p for p in posts}

    for i, p1 in enumerate(posts):
        id1 = p1["id"]
        wl1 = await get_duplicate_whitelist_for_post(id1)
        h1 = phash_cache.get(id1)
        md5_1 = p1.get("md5")

        for p2 in posts[i + 1:]:
            id2 = p2["id"]
            if id2 in wl1:
                continue

            matched = False
            match_type = ""
            diff = None

            # Check MD5 match
            md5_2 = p2.get("md5")
            if md5_1 and md5_2 and md5_1 == md5_2:
                matched = True
                match_type = "md5"
                diff = 0
            elif h1 is not None:
                h2 = phash_cache.get(id2)
                if h2 is not None:
                    d = (h1 ^ h2).bit_count()
                    if d <= 4:
                        matched = True
                        match_type = "phash"
                        diff = d

            if matched:
                pair_count += 1
                duplicate_graph[id1].add(id2)
                duplicate_graph[id2].add(id1)
                if not dry_run:
                    await add_duplicate_pair(id1, id2)

    logger.info(f"Duplicate matching complete: found {pair_count} duplicate pairs across {len(posts)} posts.")

    # 3. Identify which posts need Telegram caption/keyboard update
    posts_to_update = []
    for p in posts:
        pid = p["id"]
        partners = sorted(list(duplicate_graph[pid]))
        current_caption = p.get("caption") or ""
        clean_base = strip_all_duplicates_from_caption(current_caption)

        if partners:
            # Build target duplicate links
            links = [
                f"<a href='https://t.me/c/{clean_chat_id}/{topic_id}/{post_map[part_id]['tg_message_id']}'>Post #{post_map[part_id]['tg_message_id']}</a>"
                for part_id in partners if post_map.get(part_id, {}).get("tg_message_id")
            ]
            dup_str = f"\n<b>Duplicate:</b> {', '.join(links)}"

            # Insert directly before Source
            if "\n<a href=" in clean_base and "Source</a>" in clean_base:
                parts = clean_base.rsplit("\n<a href=", 1)
                target_caption = f"{parts[0].rstrip()}\n{dup_str}\n<a href={parts[1].lstrip()}"
            else:
                target_caption = f"{clean_base.rstrip()}\n{dup_str}"

            needs_update = (target_caption != current_caption)
            posts_to_update.append({
                "post": p,
                "target_caption": target_caption,
                "needs_kb": True,
                "action": "add_or_update_dupe",
                "partner_count": len(partners)
            })
        else:
            # Should have no duplicate text
            if "Duplicate:" in current_caption:
                target_caption = clean_base
                posts_to_update.append({
                    "post": p,
                    "target_caption": target_caption,
                    "needs_kb": False,
                    "action": "clean_dupe",
                    "partner_count": 0
                })

    logger.info(f"Posts requiring duplicate notice / keyboard: {len(posts_to_update)}.")

    if dry_run:
        logger.info("DRY RUN finished. No messages were modified.")
        return len(posts_to_update)

    # 4. Apply updates with safe rate limiting
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        updated_count = 0
        for item in posts_to_update:
            p = item["post"]
            pid = p["id"]
            msg_id = p["tg_message_id"]
            target_caption = item["target_caption"]
            kb = get_duplicate_kb(pid) if item["needs_kb"] else None

            # Skip if already matches
            current_caption = p.get("caption") or ""
            if target_caption == current_caption and not item["needs_kb"]:
                continue

            success = False
            while not success:
                try:
                    await bot.edit_message_caption(
                        chat_id=chat_id,
                        message_id=msg_id,
                        caption=target_caption,
                        parse_mode="HTML",
                        reply_markup=kb
                    )
                    await update_post_caption(pid, target_caption)
                    updated_count += 1
                    logger.info(f"[{updated_count}/{len(posts_to_update)}] Updated msg #{msg_id} (Post #{pid}) with {item['partner_count']} duplicate partner(s)")
                    success = True
                    # Safe rate limit sleep: 1.5 seconds per edit
                    await asyncio.sleep(1.5)
                except TelegramRetryAfter as e:
                    logger.warning(f"FloodWait hit! Sleeping for {e.retry_after + 1}s...")
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramAPIError as e:
                    err_text = str(e).lower()
                    if "message is not modified" in err_text:
                        success = True
                    elif "message to edit not found" in err_text:
                        logger.warning(f"Message #{msg_id} was deleted in Telegram, skipping.")
                        success = True
                    else:
                        logger.error(f"Error updating msg #{msg_id}: {e}")
                        success = True

        logger.info(f"Recalculation complete! Successfully updated {updated_count} messages in Telegram.")
    finally:
        await bot.session.close()

if __name__ == "__main__":
    is_dry = "--apply" not in sys.argv
    asyncio.run(recalculate(dry_run=is_dry))
