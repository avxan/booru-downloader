import asyncio
import logging
import config
from database import (
    get_all_active_topics,
    save_posts_batch,
    update_topic_progress,
    get_topic_min_remote_id,
)
from blacklist import is_blacklisted
from sites import get_scraper

logger = logging.getLogger(__name__)

async def run_collector():
    """
    Background worker that continuously scrapes Booru platforms
    for all active topics registered in the database.
    """
    logger.info("Collector worker started.")
    topic_last_poll: dict[int, float] = {}
    
    while True:
        try:
            active_topics = await get_all_active_topics()
            if not active_topics:
                await asyncio.sleep(5)
                continue

            did_work = False
            for topic in active_topics:
                if topic.is_paused:
                    continue

                now = asyncio.get_event_loop().time()
                # For completed topics, poll according to configured POLL_INTERVAL_SECONDS to avoid API spam & rate limits
                if topic.backfill_completed:
                    last_poll = topic_last_poll.get(topic.id, 0)
                    if now - last_poll < config.POLL_INTERVAL_SECONDS:
                        continue
                    topic_last_poll[topic.id] = now

                did_work = True

                try:
                    scraper = get_scraper(topic.site)
                except ValueError as e:
                    logger.error(f"Scraper error for topic {topic.id}: {e}")
                    continue

                # Determine which page to fetch
                page_to_fetch = 0 if topic.backfill_completed else topic.last_page
                logger.info(f"Topic {topic.id} ({topic.site} - {topic.tags}): fetching page {page_to_fetch}")

                min_id = None
                if not topic.backfill_completed and page_to_fetch > 0:
                    min_id = await get_topic_min_remote_id(topic.id)

                items = await scraper.fetch_page(topic.tags, page_to_fetch, min_id=min_id)
                
                if items is None:
                    # Scraper encountered a network error, rate limit, or timeout. Do NOT close backfill!
                    logger.warning(
                        f"Topic {topic.id} ({topic.site} - {topic.tags}): "
                        f"Temporary scraper failure on page {page_to_fetch}. Retrying next cycle."
                    )
                    failure_delay = 20.0 if topic.site == "rx" else max(10.0, config.SCRAPE_INTERVAL_SECONDS * 2)
                    await asyncio.sleep(failure_delay)
                    continue

                if not items:
                    # Truly empty page (HTTP 200 with 0 posts) => genuine end of archive
                    if not topic.backfill_completed:
                        logger.info(f"Topic {topic.id}: Backfill completed at page {page_to_fetch}.")
                        await update_topic_progress(topic.id, page_to_fetch, topic.last_post_id, backfill_done=True)
                    await asyncio.sleep(config.SCRAPE_INTERVAL_SECONDS)
                    continue

                # Guard against cursor pagination stalling (e.g. API ignoring id:<min_id>)
                if not topic.backfill_completed and topic.site == "gb" and min_id is not None:
                    if not any(it.remote_id < min_id for it in items):
                        logger.warning(
                            f"Topic {topic.id} ({topic.site}): Cursor pagination stalled at min_id={min_id} "
                            f"(no items older than cursor). Marking backfill completed to prevent infinite loop."
                        )
                        await update_topic_progress(topic.id, page_to_fetch, topic.last_post_id, backfill_done=True)
                        await asyncio.sleep(config.SCRAPE_INTERVAL_SECONDS)
                        continue

                # Prepare post records
                posts_to_insert = []
                max_id_in_batch = topic.last_post_id

                for it in items:
                    if it.remote_id > max_id_in_batch:
                        max_id_in_batch = it.remote_id

                    blocked, blocked_tag = is_blacklisted(it.tags)
                    status = "blacklisted" if blocked else "pending"
                    error_msg = f"blacklisted by {blocked_tag}" if blocked else None

                    posts_to_insert.append({
                        "topic_id": topic.id,
                        "tg_topic_id": topic.topic_id,
                        "site": topic.site,
                        "remote_id": it.remote_id,
                        "file_url": it.file_url,
                        "preview_url": it.preview_url,
                        "file_ext": it.file_ext,
                        "file_size": it.file_size,
                        "tags": it.tags,
                        "score": it.score,
                        "source_url": it.source_url,
                        "artists": ", ".join(it.artists) if it.artists else "",
                        "characters": ", ".join(it.characters) if it.characters else "",
                        "status": status,
                        "error_msg": error_msg,
                        "blocked_tag": blocked_tag if blocked else "",
                        "part_index": it.part_index,
                        "total_parts": it.total_parts,
                        "md5": getattr(it, "md5", ""),
                    })

                inserted = await save_posts_batch(posts_to_insert)
                logger.info(f"Topic {topic.id}: Added {inserted} new posts from page {page_to_fetch}")

                if not topic.backfill_completed:
                    await update_topic_progress(
                        topic.id,
                        page_to_fetch + 1,
                        max_id_in_batch,
                        backfill_done=False
                    )
                    # Fast delay during initial backfill archive collection
                    sleep_delay = 0.3 if topic.site == "nz" else 1.0
                    await asyncio.sleep(sleep_delay)
                else:
                    if max_id_in_batch > topic.last_post_id:
                        await update_topic_progress(
                            topic.id,
                            topic.last_page,
                            max_id_in_batch,
                            backfill_done=True
                        )
                    await asyncio.sleep(config.SCRAPE_INTERVAL_SECONDS)

            if not did_work:
                await asyncio.sleep(5)

        except asyncio.CancelledError:
            logger.info("Collector worker stopped.")
            break
        except Exception as e:
            logger.exception(f"Unexpected error in collector worker: {e}")
            await asyncio.sleep(5)
