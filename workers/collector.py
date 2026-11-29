import asyncio
import json
import logging
import config
from database import (
    get_all_active_topics,
    save_posts_batch,
    update_topic_progress,
    get_topic_min_remote_id,
    set_topic_pause,
)
from blacklist import is_blacklisted
from sites import get_scraper
from sites.query_parser import (
    QuerySyntaxError,
    UnsupportedSiteFilterError,
    compile_query_for_site,
)

logger = logging.getLogger(__name__)


def _build_post_rows(topic, items) -> tuple[list[dict], int]:
    """Converts scraped PostItems into DB insert dicts and tracks max remote_id."""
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

    return posts_to_insert, max_id_in_batch


async def _load_branch_cursors(topic, branches: list[str]) -> dict[str, dict]:
    """Loads or initializes per-branch backfill cursors for multi-branch OR queries."""
    parsed: dict = {}
    if topic.clause_cursors:
        try:
            raw = json.loads(topic.clause_cursors)
            if isinstance(raw, dict):
                parsed = raw
        except Exception:
            parsed = {}

    fallback_min_id = None
    if topic.last_page > 0 and topic.site == "gb" and any(b not in parsed for b in branches):
        fallback_min_id = await get_topic_min_remote_id(topic.id)

    cursors: dict[str, dict] = {}
    for branch in branches:
        entry = parsed.get(branch)
        if isinstance(entry, dict):
            cursors[branch] = {
                "page": int(entry.get("page", 0) or 0),
                "min_id": entry.get("min_id"),
                "done": bool(entry.get("done", False)),
            }
        else:
            cursors[branch] = {
                "page": topic.last_page,
                "min_id": fallback_min_id,
                "done": False,
            }
    return cursors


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
                    branches = compile_query_for_site(topic.tags, topic.site)
                except (QuerySyntaxError, UnsupportedSiteFilterError) as qerr:
                    logger.warning(
                        f"Pausing topic {topic.id} ({topic.site} - {topic.tags}): incompatible query ({qerr})"
                    )
                    await set_topic_pause(topic.chat_id, topic.topic_id, is_paused=True, site=topic.site)
                    continue
                except ValueError as e:
                    logger.error(f"Scraper error for topic {topic.id}: {e}")
                    continue

                failure_delay = 20.0 if topic.site == "rx" else max(10.0, config.SCRAPE_INTERVAL_SECONDS * 2)

                # Multi-branch backfill (for API-paginated sites rx/en/rp/gb): track independent cursor per OR branch
                if not topic.backfill_completed and topic.site != "nz" and len(branches) > 1:
                    cursors = await _load_branch_cursors(topic, branches)
                    pending_branches = [b for b in branches if not cursors[b]["done"]]
                    if not pending_branches:
                        await update_topic_progress(
                            topic.id,
                            topic.last_page,
                            topic.last_post_id,
                            backfill_done=True,
                            clause_cursors=json.dumps(cursors),
                        )
                        await asyncio.sleep(config.SCRAPE_INTERVAL_SECONDS)
                        continue

                    # Pick active branch with lowest page count for fair round-robin across OR branches
                    active_branch = min(pending_branches, key=lambda b: cursors[b]["page"])
                    cur = cursors[active_branch]
                    cur_page = cur["page"]
                    cur_min_id = cur["min_id"] if topic.site == "gb" else None

                    logger.info(
                        f"Topic {topic.id} ({topic.site} - branch '{active_branch}'): "
                        f"fetching page {cur_page} (min_id={cur_min_id})"
                    )
                    items = await scraper.fetch_branch(active_branch, cur_page, min_id=cur_min_id)

                    if items is None:
                        logger.warning(
                            f"Topic {topic.id} ({topic.site} - '{active_branch}'): "
                            f"Temporary scraper failure on page {cur_page}. Retrying next cycle."
                        )
                        await asyncio.sleep(failure_delay)
                        continue

                    cursor_stalled = (
                        topic.site == "gb"
                        and cur_min_id is not None
                        and bool(items)
                        and not any(it.remote_id < cur_min_id for it in items)
                    )
                    if not items or cursor_stalled:
                        if cursor_stalled:
                            logger.warning(
                                f"Topic {topic.id} ({topic.site} - '{active_branch}'): "
                                f"Cursor stalled at min_id={cur_min_id}. Marking branch done."
                            )
                        cur["done"] = True
                        all_done = all(cursors[b]["done"] for b in branches)
                        if all_done:
                            logger.info(f"Topic {topic.id}: Backfill completed across all {len(branches)} branches.")
                        await update_topic_progress(
                            topic.id,
                            topic.last_page + 1,
                            topic.last_post_id,
                            backfill_done=all_done,
                            clause_cursors=json.dumps(cursors),
                        )
                        await asyncio.sleep(1.0)
                        continue

                    posts_to_insert, max_id_in_batch = _build_post_rows(topic, items)
                    inserted = await save_posts_batch(posts_to_insert)
                    logger.info(
                        f"Topic {topic.id}: Added {inserted} new posts from branch '{active_branch}' page {cur_page}"
                    )

                    cur["page"] = cur_page + 1
                    if topic.site == "gb":
                        batch_min = min(it.remote_id for it in items)
                        cur["min_id"] = batch_min if cur_min_id is None else min(cur_min_id, batch_min)

                    await update_topic_progress(
                        topic.id,
                        topic.last_page + 1,
                        max_id_in_batch,
                        backfill_done=False,
                        clause_cursors=json.dumps(cursors),
                    )
                    await asyncio.sleep(1.0)
                    continue

                # Single-branch, Nozomi (self-paginated DNF), or completed-topic page-0 polling
                page_to_fetch = 0 if topic.backfill_completed else topic.last_page
                logger.info(f"Topic {topic.id} ({topic.site} - {topic.tags}): fetching page {page_to_fetch}")

                min_id = None
                if not topic.backfill_completed and page_to_fetch > 0:
                    min_id = await get_topic_min_remote_id(topic.id)

                items = await scraper.fetch_page(topic.tags, page_to_fetch, min_id=min_id)

                if items is None:
                    logger.warning(
                        f"Topic {topic.id} ({topic.site} - {topic.tags}): "
                        f"Temporary scraper failure on page {page_to_fetch}. Retrying next cycle."
                    )
                    await asyncio.sleep(failure_delay)
                    continue

                if not items:
                    if not topic.backfill_completed:
                        logger.info(f"Topic {topic.id}: Backfill completed at page {page_to_fetch}.")
                        await update_topic_progress(topic.id, page_to_fetch, topic.last_post_id, backfill_done=True)
                    await asyncio.sleep(config.SCRAPE_INTERVAL_SECONDS)
                    continue

                if not topic.backfill_completed and topic.site == "gb" and min_id is not None:
                    if not any(it.remote_id < min_id for it in items):
                        logger.warning(
                            f"Topic {topic.id} ({topic.site}): Cursor pagination stalled at min_id={min_id} "
                            f"(no items older than cursor). Marking backfill completed to prevent infinite loop."
                        )
                        await update_topic_progress(topic.id, page_to_fetch, topic.last_post_id, backfill_done=True)
                        await asyncio.sleep(config.SCRAPE_INTERVAL_SECONDS)
                        continue

                posts_to_insert, max_id_in_batch = _build_post_rows(topic, items)
                inserted = await save_posts_batch(posts_to_insert)
                logger.info(f"Topic {topic.id}: Added {inserted} new posts from page {page_to_fetch}")

                if not topic.backfill_completed:
                    await update_topic_progress(
                        topic.id,
                        page_to_fetch + 1,
                        max_id_in_batch,
                        backfill_done=False
                    )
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
