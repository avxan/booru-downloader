import aiosqlite
import json
import logging
import time
from dataclasses import dataclass
from typing import Optional
from config import DB_PATH
from blacklist import log_blacklisted_post

logger = logging.getLogger(__name__)

MAX_POST_RETRIES = 6

@dataclass
class TopicRecord:
    id: int
    chat_id: int
    topic_id: int
    site: str
    tags: str
    is_active: bool
    is_paused: bool
    backfill_completed: bool
    last_page: int
    last_post_id: int
    created_at: str
    clause_cursors: str = ""

@dataclass
class PostRecord:
    id: int
    topic_id: int
    chat_id: int
    site: str
    remote_id: int
    file_url: str
    preview_url: Optional[str]
    file_ext: str
    file_size: int
    tags: str
    score: int
    source_url: Optional[str]
    artists: str
    characters: str
    status: str
    part_index: int = 0
    total_parts: int = 1
    md5: str = ""
    phash: str = ""
    tg_message_id: int = 0
    duplicate_of_id: int = 0
    caption: str = ""

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA journal_mode = WAL;")
        await db.execute("PRAGMA synchronous = NORMAL;")
        await db.execute("PRAGMA cache_size = -16000;")
        await db.execute("PRAGMA temp_store = MEMORY;")

        # Recreate topics table with UNIQUE(chat_id, topic_id, site) if needed
        await db.execute("""
            CREATE TABLE IF NOT EXISTS topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                topic_id INTEGER NOT NULL,
                site TEXT NOT NULL,
                tags TEXT NOT NULL,
                is_active INTEGER DEFAULT 1,
                is_paused INTEGER DEFAULT 0,
                backfill_completed INTEGER DEFAULT 0,
                last_page INTEGER DEFAULT 0,
                last_post_id INTEGER DEFAULT 0,
                clause_cursors TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, topic_id, site)
            );
        """)
        try:
            await db.execute("ALTER TABLE topics ADD COLUMN clause_cursors TEXT DEFAULT '';")
        except Exception:
            pass

        await db.execute("""
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic_id INTEGER NOT NULL,
                site TEXT NOT NULL,
                remote_id INTEGER NOT NULL,
                file_url TEXT NOT NULL,
                preview_url TEXT,
                file_ext TEXT,
                file_size INTEGER DEFAULT 0,
                tags TEXT,
                score INTEGER DEFAULT 0,
                source_url TEXT,
                artists TEXT DEFAULT '',
                characters TEXT DEFAULT '',
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                posted_at TIMESTAMP,
                error_msg TEXT,
                part_index INTEGER DEFAULT 0,
                total_parts INTEGER DEFAULT 1,
                retry_count INTEGER DEFAULT 0,
                next_retry_at REAL DEFAULT 0,
                UNIQUE(site, remote_id, part_index, topic_id)
            );
        """)

        # Column migrations
        try:
            await db.execute("ALTER TABLE posts ADD COLUMN artists TEXT DEFAULT '';")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE posts ADD COLUMN characters TEXT DEFAULT '';")
        except Exception:
            pass
        for col_name, col_type in [
            ("md5", "TEXT DEFAULT ''"),
            ("phash", "TEXT DEFAULT ''"),
            ("tg_message_id", "INTEGER DEFAULT 0"),
            ("duplicate_of_id", "INTEGER DEFAULT 0"),
            ("caption", "TEXT DEFAULT ''"),
            ("retry_count", "INTEGER DEFAULT 0"),
            ("next_retry_at", "REAL DEFAULT 0"),
        ]:
            try:
                await db.execute(f"ALTER TABLE posts ADD COLUMN {col_name} {col_type};")
            except Exception:
                pass

        await db.execute("CREATE INDEX IF NOT EXISTS idx_posts_topic_md5 ON posts(topic_id, md5);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_posts_topic_phash ON posts(topic_id, phash);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_posts_pending_sort ON posts(status, remote_id, part_index, id);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_posts_pending_retry ON posts(status, next_retry_at, remote_id, part_index, id);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_posts_topic_status_tgmsg ON posts(topic_id, status, tg_message_id);")

        # Check if part_index migration is needed for multi-image posts
        async with db.execute("PRAGMA table_info(posts)") as pragma_cur:
            cols = [r[1] for r in await pragma_cur.fetchall()]
        
        if "part_index" not in cols:
            logger.info("Migrating posts table to support multi-image posts...")
            await db.execute("""
                CREATE TABLE posts_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic_id INTEGER NOT NULL,
                    site TEXT NOT NULL,
                    remote_id INTEGER NOT NULL,
                    file_url TEXT NOT NULL,
                    preview_url TEXT,
                    file_ext TEXT,
                    file_size INTEGER DEFAULT 0,
                    tags TEXT,
                    score INTEGER DEFAULT 0,
                    source_url TEXT,
                    artists TEXT DEFAULT '',
                    characters TEXT DEFAULT '',
                    status TEXT DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    posted_at TIMESTAMP,
                    error_msg TEXT,
                    part_index INTEGER DEFAULT 0,
                    total_parts INTEGER DEFAULT 1,
                    UNIQUE(site, remote_id, part_index, topic_id)
                );
            """)
            await db.execute("""
                INSERT INTO posts_new (
                    id, topic_id, site, remote_id, file_url, preview_url,
                    file_ext, file_size, tags, score, source_url,
                    artists, characters, status, created_at, posted_at, error_msg,
                    part_index, total_parts
                )
                SELECT 
                    id, topic_id, site, remote_id, file_url, preview_url,
                    file_ext, file_size, tags, score, source_url,
                    artists, characters, status, created_at, posted_at, error_msg,
                    0, 1
                FROM posts;
            """)
            await db.execute("DROP TABLE posts;")
            await db.execute("ALTER TABLE posts_new RENAME TO posts;")
            await db.commit()
            logger.info("Posts table migration complete.")

        # Votes table for inline rating
        await db.execute("""
            CREATE TABLE IF NOT EXISTS post_votes (
                post_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                vote INTEGER NOT NULL,
                PRIMARY KEY (post_id, user_id)
            );
        """)

        # Topic metadata (stores pinned dashboard message ID and topic title)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS topic_meta (
                chat_id INTEGER NOT NULL,
                topic_id INTEGER NOT NULL,
                pinned_msg_id INTEGER DEFAULT 0,
                topic_name TEXT DEFAULT '',
                PRIMARY KEY (chat_id, topic_id)
            );
        """)

        # Duplicate whitelist (pairs of posts explicitly marked as NOT duplicates by user)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS duplicate_whitelist (
                post_id_1 INTEGER NOT NULL,
                post_id_2 INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (post_id_1, post_id_2)
            );
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_dup_whitelist_p1 ON duplicate_whitelist(post_id_1);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_dup_whitelist_p2 ON duplicate_whitelist(post_id_2);")

        # Post duplicates (many-to-many active duplicate connections between posts)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS post_duplicates (
                post_id_1 INTEGER NOT NULL,
                post_id_2 INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (post_id_1, post_id_2)
            );
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_post_dup_1 ON post_duplicates(post_id_1);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_post_dup_2 ON post_duplicates(post_id_2);")

        # Indexes for fast querying of queue and stats
        await db.execute("CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status, remote_id);")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_posts_topic_status ON posts(topic_id, status);")
        await db.commit()

async def save_topic_meta(chat_id: int, topic_id: int, pinned_msg_id: int, topic_name: str = ""):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO topic_meta (chat_id, topic_id, pinned_msg_id, topic_name)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, topic_id) DO UPDATE SET
                pinned_msg_id = CASE WHEN excluded.pinned_msg_id > 0 THEN excluded.pinned_msg_id ELSE topic_meta.pinned_msg_id END,
                topic_name = CASE WHEN excluded.topic_name != '' THEN excluded.topic_name ELSE topic_meta.topic_name END;
        """, (chat_id, topic_id, pinned_msg_id, topic_name))
        await db.commit()

async def get_topic_meta(chat_id: int, topic_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM topic_meta WHERE chat_id = ? AND topic_id = ?",
            (chat_id, topic_id)
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            return {
                "chat_id": row["chat_id"],
                "topic_id": row["topic_id"],
                "pinned_msg_id": row["pinned_msg_id"],
                "topic_name": row["topic_name"]
            }

async def add_or_update_topic(chat_id: int, topic_id: int, site: str, tags: str):
    site_clean = site.lower().strip()
    tags_clean = tags.strip()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        # Check if topic already existed with different tags
        async with db.execute(
            "SELECT id, tags FROM topics WHERE chat_id = ? AND topic_id = ? AND site = ?",
            (chat_id, topic_id, site_clean)
        ) as cursor:
            existing = await cursor.fetchone()

        if existing:
            topic_db_id = existing["id"]
            old_tags = existing["tags"]
            # If tags changed, clear old pending posts so they don't block the new queue!
            if old_tags.strip() != tags_clean:
                await db.execute(
                    "DELETE FROM posts WHERE topic_id = ? AND status = 'pending'",
                    (topic_db_id,)
                )

        await db.execute("""
            INSERT INTO topics (chat_id, topic_id, site, tags, is_active, is_paused, backfill_completed, last_page, last_post_id, clause_cursors)
            VALUES (?, ?, ?, ?, 1, 0, 0, 0, 0, '')
            ON CONFLICT(chat_id, topic_id, site) DO UPDATE SET
                is_active = 1,
                is_paused = 0,
                tags = excluded.tags,
                backfill_completed = CASE WHEN topics.tags = excluded.tags THEN topics.backfill_completed ELSE 0 END,
                last_page = CASE WHEN topics.tags = excluded.tags THEN topics.last_page ELSE 0 END,
                last_post_id = CASE WHEN topics.tags = excluded.tags THEN topics.last_post_id ELSE 0 END,
                clause_cursors = CASE WHEN topics.tags = excluded.tags THEN topics.clause_cursors ELSE '' END;
        """, (chat_id, topic_id, site_clean, tags_clean))
        await db.commit()

async def get_topics_for_thread(chat_id: int, topic_id: int) -> list[TopicRecord]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM topics WHERE chat_id = ? AND topic_id = ? AND is_active = 1",
            (chat_id, topic_id)
        ) as cursor:
            rows = await cursor.fetchall()
            return [
                TopicRecord(
                    id=row["id"],
                    chat_id=row["chat_id"],
                    topic_id=row["topic_id"],
                    site=row["site"],
                    tags=row["tags"],
                    is_active=bool(row["is_active"]),
                    is_paused=bool(row["is_paused"]),
                    backfill_completed=bool(row["backfill_completed"]),
                    last_page=row["last_page"],
                    last_post_id=row["last_post_id"],
                    created_at=row["created_at"],
                    clause_cursors=(row["clause_cursors"] or "") if "clause_cursors" in row.keys() else "",
                )
                for row in rows
            ]

async def set_topic_pause(chat_id: int, topic_id: int, is_paused: bool, site: Optional[str] = None):
    async with aiosqlite.connect(DB_PATH) as db:
        if site:
            await db.execute(
                "UPDATE topics SET is_paused = ? WHERE chat_id = ? AND topic_id = ? AND site = ?",
                (1 if is_paused else 0, chat_id, topic_id, site.lower().strip())
            )
        else:
            await db.execute(
                "UPDATE topics SET is_paused = ? WHERE chat_id = ? AND topic_id = ?",
                (1 if is_paused else 0, chat_id, topic_id)
            )
        await db.commit()

async def resume_topic_backfill(chat_id: int, topic_id: int, site: Optional[str] = None):
    """Resets backfill_completed flag to 0 so collector resumes archiving older posts."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if site:
            query = "SELECT id, clause_cursors FROM topics WHERE chat_id = ? AND topic_id = ? AND site = ?"
            params = (chat_id, topic_id, site.lower().strip())
        else:
            query = "SELECT id, clause_cursors FROM topics WHERE chat_id = ? AND topic_id = ?"
            params = (chat_id, topic_id)

        async with db.execute(query, params) as cur:
            rows = await cur.fetchall()

        for r in rows:
            raw_cc = r["clause_cursors"] if "clause_cursors" in r.keys() else ""
            new_cc = raw_cc or ""
            if new_cc:
                try:
                    parsed = json.loads(new_cc)
                    if isinstance(parsed, dict):
                        for v in parsed.values():
                            if isinstance(v, dict):
                                v["done"] = False
                        new_cc = json.dumps(parsed)
                except Exception:
                    new_cc = ""
            await db.execute(
                "UPDATE topics SET backfill_completed = 0, clause_cursors = ? WHERE id = ?",
                (new_cc, r["id"])
            )
        await db.commit()

async def get_topic_min_remote_id(topic_db_id: int) -> Optional[int]:
    """Returns the lowest remote_id recorded for a topic, used for cursor pagination."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT MIN(remote_id) FROM posts WHERE topic_id = ?", (topic_db_id,)) as cur:
            row = await cur.fetchone()
            return row[0] if row and row[0] is not None else None

async def delete_topic(chat_id: int, topic_id: int, site: Optional[str] = None, purge_meta: bool = True):
    """
    Hard delete: completely removes topic, all its posts, votes,
    and metadata from the database.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        if site:
            # Find topic db id
            async with db.execute(
                "SELECT id FROM topics WHERE chat_id = ? AND topic_id = ? AND site = ?",
                (chat_id, topic_id, site.lower().strip())
            ) as cursor:
                rows = await cursor.fetchall()
            for r in rows:
                tid = r[0]
                await db.execute("DELETE FROM post_votes WHERE post_id IN (SELECT id FROM posts WHERE topic_id = ?)", (tid,))
                await db.execute("DELETE FROM posts WHERE topic_id = ?", (tid,))
                await db.execute("DELETE FROM topics WHERE id = ?", (tid,))

            if purge_meta:
                async with db.execute(
                    "SELECT COUNT(*) FROM topics WHERE chat_id = ? AND topic_id = ?",
                    (chat_id, topic_id)
                ) as cursor:
                    count_row = await cursor.fetchone()
                    if count_row and count_row[0] == 0:
                        await db.execute("DELETE FROM topic_meta WHERE chat_id = ? AND topic_id = ?", (chat_id, topic_id))
        else:
            async with db.execute(
                "SELECT id FROM topics WHERE chat_id = ? AND topic_id = ?",
                (chat_id, topic_id)
            ) as cursor:
                rows = await cursor.fetchall()
            for r in rows:
                tid = r[0]
                await db.execute("DELETE FROM post_votes WHERE post_id IN (SELECT id FROM posts WHERE topic_id = ?)", (tid,))
                await db.execute("DELETE FROM posts WHERE topic_id = ?", (tid,))
            await db.execute("DELETE FROM topics WHERE chat_id = ? AND topic_id = ?", (chat_id, topic_id))
            if purge_meta:
                await db.execute("DELETE FROM topic_meta WHERE chat_id = ? AND topic_id = ?", (chat_id, topic_id))

        await db.commit()

async def purge_all_inactive_topics():
    """Removes all inactive topics and their associated data (hard delete)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT id, chat_id, topic_id FROM topics WHERE is_active = 0") as cursor:
            rows = await cursor.fetchall()
        for r in rows:
            tid, chat_id, topic_id = r[0], r[1], r[2]
            await db.execute("DELETE FROM post_votes WHERE post_id IN (SELECT id FROM posts WHERE topic_id = ?)", (tid,))
            await db.execute("DELETE FROM posts WHERE topic_id = ?", (tid,))
            await db.execute("DELETE FROM topics WHERE id = ?", (tid,))
            async with db.execute("SELECT COUNT(*) FROM topics WHERE chat_id = ? AND topic_id = ?", (chat_id, topic_id)) as c:
                left = await c.fetchone()
                if left and left[0] == 0:
                    await db.execute("DELETE FROM topic_meta WHERE chat_id = ? AND topic_id = ?", (chat_id, topic_id))
        await db.commit()

async def clear_topic_queue(chat_id: int, topic_id: int, site: Optional[str] = None) -> int:
    """Removes all pending (unposted) posts for a topic. Returns count of deleted posts."""
    deleted_total = 0
    async with aiosqlite.connect(DB_PATH) as db:
        if site:
            async with db.execute(
                "SELECT id FROM topics WHERE chat_id = ? AND topic_id = ? AND site = ?",
                (chat_id, topic_id, site.lower().strip())
            ) as cursor:
                rows = await cursor.fetchall()
        else:
            async with db.execute(
                "SELECT id FROM topics WHERE chat_id = ? AND topic_id = ?",
                (chat_id, topic_id)
            ) as cursor:
                rows = await cursor.fetchall()

        for r in rows:
            cursor = await db.execute("DELETE FROM posts WHERE topic_id = ? AND status = 'pending'", (r[0],))
            deleted_total += cursor.rowcount
        await db.commit()
    return deleted_total

async def get_all_active_topics() -> list[TopicRecord]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM topics WHERE is_active = 1") as cursor:
            rows = await cursor.fetchall()
            return [
                TopicRecord(
                    id=r["id"],
                    chat_id=r["chat_id"],
                    topic_id=r["topic_id"],
                    site=r["site"],
                    tags=r["tags"],
                    is_active=bool(r["is_active"]),
                    is_paused=bool(r["is_paused"]),
                    backfill_completed=bool(r["backfill_completed"]),
                    last_page=r["last_page"],
                    last_post_id=r["last_post_id"],
                    created_at=r["created_at"],
                    clause_cursors=(r["clause_cursors"] or "") if "clause_cursors" in r.keys() else "",
                )
                for r in rows
            ]

async def update_topic_progress(
    topic_db_id: int,
    last_page: int,
    last_post_id: int,
    backfill_done: bool,
    clause_cursors: Optional[str] = None,
):
    async with aiosqlite.connect(DB_PATH) as db:
        if clause_cursors is None:
            await db.execute("""
                UPDATE topics SET 
                    last_page = ?,
                    last_post_id = MAX(last_post_id, ?),
                    backfill_completed = ?
                WHERE id = ?
            """, (last_page, last_post_id, 1 if backfill_done else 0, topic_db_id))
        else:
            await db.execute("""
                UPDATE topics SET 
                    last_page = ?,
                    last_post_id = MAX(last_post_id, ?),
                    backfill_completed = ?,
                    clause_cursors = ?
                WHERE id = ?
            """, (last_page, last_post_id, 1 if backfill_done else 0, clause_cursors, topic_db_id))
        await db.commit()

async def save_posts_batch(posts_data: list[dict]) -> int:
    """Inserts posts ignoring duplicates. Returns count of newly added posts."""
    if not posts_data:
        return 0
    
    inserted_count = 0
    async with aiosqlite.connect(DB_PATH) as db:
        for p in posts_data:
            cursor = await db.execute("""
                INSERT OR IGNORE INTO posts (
                    topic_id, site, remote_id, file_url, preview_url, 
                    file_ext, file_size, tags, score, source_url, 
                    artists, characters, status, part_index, total_parts,
                    error_msg, md5
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                p["topic_id"], p["site"], p["remote_id"], p["file_url"],
                p.get("preview_url"), p.get("file_ext", ""), p.get("file_size", 0),
                p.get("tags", ""), p.get("score", 0), p.get("source_url"),
                p.get("artists", ""), p.get("characters", ""),
                p.get("status", "pending"),
                p.get("part_index", 0),
                p.get("total_parts", 1),
                p.get("error_msg"),
                p.get("md5", "")
            ))
            if cursor.rowcount > 0:
                inserted_count += 1
                if p.get("status") == "blacklisted":
                    blocked_tag = p.get("blocked_tag") or (p.get("error_msg") or "").replace("blacklisted by ", "")
                    log_blacklisted_post(
                        site=p["site"],
                        remote_id=p["remote_id"],
                        source_url=p.get("source_url") or "",
                        blocked_tag=blocked_tag,
                        topic_id=p.get("tg_topic_id", 0)
                    )
        await db.commit()
    return inserted_count

_LAST_SERVICED_TOPIC_ROWID: int = 0

async def get_next_pending_post(skip_post_ids: Optional[set[int]] = None) -> Optional[PostRecord]:
    """
    Fetches the next unposted post across active, non-paused topics whose archive backfill is complete.
    Uses Round-Robin scheduling across topics to prevent topic starvation,
    while maintaining strict chronological order (remote_id ASC, part_index ASC, id ASC) within each topic.
    """
    global _LAST_SERVICED_TOPIC_ROWID

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        # 1. Get all eligible active topics in stable ascending ID order
        async with db.execute("""
            SELECT id, chat_id, topic_id AS tg_topic_id
            FROM topics
            WHERE is_active = 1 AND is_paused = 0 AND backfill_completed = 1
            ORDER BY id ASC
        """) as cur:
            active_topics = await cur.fetchall()

        if not active_topics:
            return None

        topic_ids = [t["id"] for t in active_topics]
        # Circular Round-Robin: start right after the last serviced topic ID
        split_idx = 0
        for idx, tid in enumerate(topic_ids):
            if tid > _LAST_SERVICED_TOPIC_ROWID:
                split_idx = idx
                break
        ordered_topics = topic_ids[split_idx:] + topic_ids[:split_idx]

        # 2. Iterate through topics in Round-Robin order to find the first one with a pending post
        now_ts = time.time()
        skip_clause = ""
        skip_params: list = []
        if skip_post_ids:
            placeholders = ",".join("?" for _ in skip_post_ids)
            skip_clause = f"AND p.id NOT IN ({placeholders})"
            skip_params = list(skip_post_ids)

        for tid in ordered_topics:
            query = f"""
                SELECT p.*, t.chat_id, t.topic_id AS tg_topic_id
                FROM posts p
                JOIN topics t ON p.topic_id = t.id
                WHERE p.topic_id = ? AND p.status = 'pending'
                  AND COALESCE(p.next_retry_at, 0) <= ?
                  {skip_clause}
                ORDER BY p.remote_id ASC, p.part_index ASC, p.id ASC
                LIMIT 1
            """
            async with db.execute(query, [tid, now_ts] + skip_params) as cur:
                row = await cur.fetchone()
                if row:
                    _LAST_SERVICED_TOPIC_ROWID = tid
                    return PostRecord(
                        id=row["id"],
                        topic_id=row["tg_topic_id"],
                        chat_id=row["chat_id"],
                        site=row["site"],
                        remote_id=row["remote_id"],
                        file_url=row["file_url"],
                        preview_url=row["preview_url"],
                        file_ext=row["file_ext"],
                        file_size=row["file_size"],
                        tags=row["tags"],
                        score=row["score"],
                        source_url=row["source_url"],
                        artists=row["artists"] or "",
                        characters=row["characters"] or "",
                        status=row["status"],
                        part_index=row["part_index"] or 0 if "part_index" in row.keys() else 0,
                        total_parts=row["total_parts"] or 1 if "total_parts" in row.keys() else 1,
                        md5=row["md5"] or "" if "md5" in row.keys() else "",
                        phash=row["phash"] or "" if "phash" in row.keys() else "",
                        tg_message_id=row["tg_message_id"] or 0 if "tg_message_id" in row.keys() else 0,
                        duplicate_of_id=row["duplicate_of_id"] or 0 if "duplicate_of_id" in row.keys() else 0,
                        caption=row["caption"] or "" if "caption" in row.keys() else ""
                    )

        return None

async def mark_post_status(post_id: int, status: str, error_msg: Optional[str] = None, permanent: bool = False):
    async with aiosqlite.connect(DB_PATH) as db:
        if status == 'uploaded':
            await db.execute(
                "UPDATE posts SET status = ?, posted_at = CURRENT_TIMESTAMP, error_msg = NULL, retry_count = 0, next_retry_at = 0 WHERE id = ?",
                (status, post_id)
            )
        elif permanent and status == 'failed':
            await db.execute(
                "UPDATE posts SET status = ?, error_msg = ?, retry_count = ?, next_retry_at = 0 WHERE id = ?",
                (status, error_msg, MAX_POST_RETRIES, post_id)
            )
        else:
            await db.execute(
                "UPDATE posts SET status = ?, error_msg = ?, next_retry_at = 0 WHERE id = ?",
                (status, error_msg, post_id)
            )
        await db.commit()

async def record_post_failure(
    post_id: int,
    error_msg: str,
    cooldown_seconds: Optional[float] = None,
    min_cooldown: float = 0.0,
    max_retries: int = MAX_POST_RETRIES,
) -> tuple[int, bool]:
    """
    Records a transient failure for a post, advancing retry_count and setting next_retry_at.
    Marks the post permanently 'failed' once max_retries is reached so it does not loop forever.
    Returns (new_retry_count, is_permanent_failure).
    """
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COALESCE(retry_count, 0) FROM posts WHERE id = ?",
            (post_id,)
        ) as cur:
            row = await cur.fetchone()
        current_retries = int(row[0]) if row and row[0] is not None else 0
        new_retries = current_retries + 1
        permanent = new_retries >= max_retries

        if permanent:
            await db.execute(
                "UPDATE posts SET status = 'failed', error_msg = ?, retry_count = ?, next_retry_at = 0 WHERE id = ?",
                (error_msg, new_retries, post_id)
            )
        else:
            backoff = min(3600.0, 60.0 * (2 ** max(0, new_retries - 1))) if cooldown_seconds is None else cooldown_seconds
            effective_cooldown = max(min_cooldown, backoff)
            next_retry = time.time() + max(0.0, effective_cooldown)
            await db.execute(
                "UPDATE posts SET status = 'pending', error_msg = ?, retry_count = ?, next_retry_at = ? WHERE id = ?",
                (error_msg, new_retries, next_retry, post_id)
            )
        await db.commit()
        return new_retries, permanent

async def mark_post_uploaded(
    post_id: int, 
    tg_message_id: int, 
    md5: str = "", 
    phash: str = "", 
    duplicate_of_id: int = 0,
    caption: str = ""
):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            UPDATE posts 
            SET status = 'uploaded', 
                posted_at = CURRENT_TIMESTAMP, 
                error_msg = NULL,
                retry_count = 0,
                next_retry_at = 0,
                tg_message_id = ?,
                md5 = CASE WHEN ? != '' THEN ? ELSE md5 END,
                phash = ?,
                duplicate_of_id = ?,
                caption = ?
            WHERE id = ?
        """, (tg_message_id, md5, md5, phash, duplicate_of_id, caption, post_id))
        await db.commit()

async def update_post_caption(post_id: int, caption: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE posts SET caption = ? WHERE id = ?", (caption, post_id))
        await db.commit()

async def get_post_by_id(post_id: int) -> Optional[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM posts WHERE id = ?", (post_id,)) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            return dict(row)

async def add_duplicate_whitelist_pair(post_id_1: int, post_id_2: int):
    """Marks two posts as explicitly NOT duplicates of each other."""
    if post_id_1 == post_id_2 or post_id_1 <= 0 or post_id_2 <= 0:
        return
    a, b = min(post_id_1, post_id_2), max(post_id_1, post_id_2)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT OR IGNORE INTO duplicate_whitelist (post_id_1, post_id_2)
            VALUES (?, ?)
        """, (a, b))
        await db.commit()

async def get_duplicate_whitelist_for_post(post_id: int) -> set[int]:
    """Returns a set of all post IDs that are whitelisted against post_id."""
    if post_id <= 0:
        return set()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""
            SELECT post_id_2 FROM duplicate_whitelist WHERE post_id_1 = ?
            UNION
            SELECT post_id_1 FROM duplicate_whitelist WHERE post_id_2 = ?
        """, (post_id, post_id)) as cur:
            rows = await cur.fetchall()
            return {r[0] for r in rows}

async def add_duplicate_pair(post_id_1: int, post_id_2: int):
    """Saves a bidirectional duplicate connection between two posts."""
    if post_id_1 == post_id_2 or post_id_1 <= 0 or post_id_2 <= 0:
        return
    a, b = min(post_id_1, post_id_2), max(post_id_1, post_id_2)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT OR IGNORE INTO post_duplicates (post_id_1, post_id_2)
            VALUES (?, ?)
        """, (a, b))
        await db.commit()

async def remove_duplicate_pair(post_id_1: int, post_id_2: int):
    """Removes duplicate connection between two posts."""
    if post_id_1 <= 0 or post_id_2 <= 0:
        return
    a, b = min(post_id_1, post_id_2), max(post_id_1, post_id_2)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            DELETE FROM post_duplicates
            WHERE post_id_1 = ? AND post_id_2 = ?
        """, (a, b))
        await db.commit()

async def count_duplicate_links_for_post(post_id: int) -> int:
    """Returns number of active duplicate links for a post."""
    if post_id <= 0:
        return 0
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""
            SELECT COUNT(*) FROM post_duplicates
            WHERE post_id_1 = ? OR post_id_2 = ?
        """, (post_id, post_id)) as cur:
            row = await cur.fetchone()
            return row[0] if row else 0

async def find_all_duplicate_posts(
    chat_id: int, 
    tg_topic_id: int, 
    md5: str = "", 
    phash: str = "", 
    current_post_id: int = 0,
    threshold: int = 4
) -> list[dict]:
    """
    Finds uploaded posts in the same forum topic matching the current post
    by exact MD5 or visual pHash (Hamming distance <= threshold).
    Excludes posts whitelisted for current_post_id.
    """
    whitelisted_ids = await get_duplicate_whitelist_for_post(current_post_id) if current_post_id > 0 else set()
    matches = {}

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        # 1. Exact MD5 check
        if md5:
            async with db.execute("""
                SELECT p.id, p.site, p.remote_id, p.source_url, p.tg_message_id, p.caption, p.md5, p.phash
                FROM posts p
                JOIN topics t ON p.topic_id = t.id
                WHERE t.chat_id = ? AND t.topic_id = ? AND p.status = 'uploaded' AND p.tg_message_id > 0
                  AND p.id != ? AND p.md5 = ? AND p.md5 != ''
                ORDER BY p.id ASC
            """, (chat_id, tg_topic_id, current_post_id, md5)) as cur:
                rows = await cur.fetchall()
                for row in rows:
                    if row["id"] not in whitelisted_ids:
                        matches[row["id"]] = {
                            "id": row["id"],
                            "site": row["site"],
                            "remote_id": row["remote_id"],
                            "source_url": row["source_url"],
                            "tg_message_id": row["tg_message_id"],
                            "caption": row["caption"] or "",
                            "match_type": "md5",
                            "diff": 0
                        }

        # 2. Perceptual hash (pHash) check via fast native bit_count (zero NumPy/ImageHash RAM overhead)
        if phash:
            try:
                curr_int = int(phash, 16)
            except Exception:
                curr_int = None

            if curr_int is not None:
                async with db.execute("""
                    SELECT p.id, p.site, p.remote_id, p.source_url, p.tg_message_id, p.caption, p.md5, p.phash
                    FROM posts p
                    JOIN topics t ON p.topic_id = t.id
                    WHERE t.chat_id = ? AND t.topic_id = ? AND p.status = 'uploaded' AND p.tg_message_id > 0
                      AND p.id != ? AND p.phash != ''
                    ORDER BY p.id ASC
                """, (chat_id, tg_topic_id, current_post_id)) as cur:
                    rows = await cur.fetchall()

                for row in rows:
                    p_id = row["id"]
                    if p_id in whitelisted_ids or p_id in matches:
                        continue
                    try:
                        cand_int = int(row["phash"], 16)
                        diff = (curr_int ^ cand_int).bit_count()
                        if diff <= threshold:
                            matches[p_id] = {
                                "id": p_id,
                                "site": row["site"],
                                "remote_id": row["remote_id"],
                                "source_url": row["source_url"],
                                "tg_message_id": row["tg_message_id"],
                                "caption": row["caption"] or "",
                                "match_type": "phash",
                                "diff": diff
                            }
                    except Exception:
                        continue

    return sorted(matches.values(), key=lambda x: x["id"])

async def find_duplicate_post(
    chat_id: int, 
    tg_topic_id: int, 
    md5: str = "", 
    phash: str = "", 
    current_post_id: int = 0,
    threshold: int = 4
) -> Optional[dict]:
    """Finds first matching duplicate post, or None."""
    all_dups = await find_all_duplicate_posts(chat_id, tg_topic_id, md5, phash, current_post_id, threshold)
    return all_dups[0] if all_dups else None

async def get_linked_duplicate_posts(post_id: int) -> list[dict]:
    """Finds all uploaded posts connected to post_id in post_duplicates or legacy cluster."""
    whitelisted_ids = await get_duplicate_whitelist_for_post(post_id) if post_id > 0 else set()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row

        # 1. Query from post_duplicates
        async with db.execute("""
            SELECT p.id, p.tg_message_id, p.caption, p.duplicate_of_id, p.status
            FROM posts p
            WHERE p.status = 'uploaded' AND p.tg_message_id > 0 AND p.id != ?
              AND p.id IN (
                  SELECT post_id_2 FROM post_duplicates WHERE post_id_1 = ?
                  UNION
                  SELECT post_id_1 FROM post_duplicates WHERE post_id_2 = ?
              )
            ORDER BY p.id ASC
        """, (post_id, post_id, post_id)) as cur:
            rows = await cur.fetchall()

        if rows:
            return [dict(r) for r in rows if r["id"] not in whitelisted_ids]

        # 2. Fallback to legacy duplicate_of_id
        async with db.execute("SELECT id, duplicate_of_id FROM posts WHERE id = ?", (post_id,)) as cur:
            row = await cur.fetchone()
            if not row:
                return []
            dup_of = row["duplicate_of_id"] or 0

        root_id = dup_of if dup_of > 0 else post_id

        async with db.execute("""
            SELECT id, tg_message_id, caption, duplicate_of_id, status
            FROM posts
            WHERE status = 'uploaded' AND tg_message_id > 0 AND id != ?
              AND (id = ? OR duplicate_of_id = ?)
            ORDER BY id ASC
        """, (post_id, root_id, root_id)) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows if r["id"] not in whitelisted_ids]

async def unlink_duplicate_post(post_id: int):
    """Clears duplicate_of_id for post_id, and if post_id was root, elects a new root for remaining posts."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("UPDATE posts SET duplicate_of_id = 0 WHERE id = ?", (post_id,))
        
        async with db.execute("""
            SELECT id FROM posts 
            WHERE duplicate_of_id = ? AND status = 'uploaded' AND tg_message_id > 0
            ORDER BY id ASC
        """, (post_id,)) as cur:
            children = await cur.fetchall()

        if children:
            new_root_id = children[0]["id"]
            await db.execute("UPDATE posts SET duplicate_of_id = 0 WHERE id = ?", (new_root_id,))
            if len(children) > 1:
                await db.execute("""
                    UPDATE posts SET duplicate_of_id = ? 
                    WHERE duplicate_of_id = ? AND id != ?
                """, (new_root_id, post_id, new_root_id))
        await db.commit()

async def reset_failed_posts(max_retries: int = MAX_POST_RETRIES) -> int:
    """Resets failed posts that have not exhausted max_retries back to pending."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "UPDATE posts SET status = 'pending', error_msg = NULL, next_retry_at = 0 WHERE status = 'failed' AND COALESCE(retry_count, 0) < ?",
            (max_retries,)
        )
        await db.commit()
        return cursor.rowcount

async def update_post_artists_characters(post_id: int, artists: str, characters: str):
    """Updates artists and characters fields for a specific post in the database."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE posts SET artists = ?, characters = ? WHERE id = ?",
            (artists, characters, post_id)
        )
        await db.commit()


async def get_topic_stats(chat_id: int, topic_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT 
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'uploaded' THEN 1 ELSE 0 END) AS uploaded,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'blacklisted' THEN 1 ELSE 0 END) AS blacklisted,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN status = 'too_large' THEN 1 ELSE 0 END) AS too_large
            FROM posts p
            JOIN topics t ON p.topic_id = t.id
            WHERE t.chat_id = ? AND t.topic_id = ?
        """, (chat_id, topic_id)) as cursor:
            row = await cursor.fetchone()
            return {
                "total": row["total"] or 0,
                "uploaded": row["uploaded"] or 0,
                "pending": row["pending"] or 0,
                "blacklisted": row["blacklisted"] or 0,
                "failed": row["failed"] or 0,
                "too_large": row["too_large"] or 0
            }


async def get_recent_blacklisted(limit: int = 10) -> list[dict]:
    """Fetches recently blacklisted posts with topic and reason details."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT p.id, p.site, p.remote_id, p.source_url, p.tags, p.error_msg, p.created_at, t.topic_id AS tg_topic_id
            FROM posts p
            LEFT JOIN topics t ON p.topic_id = t.id
            WHERE p.status = 'blacklisted'
            ORDER BY p.id DESC
            LIMIT ?
        """, (limit,)) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

