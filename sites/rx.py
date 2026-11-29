import asyncio
import aiohttp
import json
import logging
from typing import Optional
import config
from .base import BaseScraper, PostItem
from .rx_classifier import classify_rx_tags

logger = logging.getLogger(__name__)

def format_rx_query(tags: str) -> str:
    """Translates '|' delimiter into Rule34 native '( tag1 ~ tag2 )' OR syntax."""
    tags = tags.strip()
    if not tags:
        return ""
    if "|" in tags:
        clauses = [c.strip().strip("()") for c in tags.split("|") if c.strip()]
        if len(clauses) > 1:
            return f"( {' ~ '.join(clauses)} )"
    return tags

class Rule34Scraper(BaseScraper):
    BASE_URL = "https://api.rule34.xxx/index.php"

    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 BooruDownloader/1.0"
        }

    async def fetch_page(self, tags: str, page: int, limit: int = 100, **kwargs) -> Optional[list[PostItem]]:
        if page > 2000:
            logger.info(f"Rule34 search reached API depth limit (pid={page}) for tags '{tags}'. Marking end of archive.")
            return []

        query_tags = format_rx_query(tags)
        params = {
            "page": "dapi",
            "s": "post",
            "q": "index",
            "json": "1",
            "limit": str(limit),
            "pid": str(page),
            "tags": query_tags
        }
        if config.RX_API_KEY and config.RX_USER_ID:
            params["api_key"] = config.RX_API_KEY
            params["user_id"] = config.RX_USER_ID

        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(headers=self.headers, timeout=timeout) as session:
            try:
                for attempt in range(2):
                    async with session.get(self.BASE_URL, params=params) as response:
                        if response.status == 429:
                            logger.warning(f"Rule34 API rate limited (429) for page {page}. Waiting 10s before retry (attempt {attempt + 1}/2)...")
                            if attempt == 0:
                                await asyncio.sleep(10)
                                continue
                            return None
                        if response.status != 200:
                            logger.warning(f"Rule34 API error {response.status} for page {page}")
                            return None
                        
                        text = await response.text()
                        if not text.strip() or text.strip() == "[]":
                            return []

                        try:
                            data = json.loads(text)
                        except Exception:
                            lower_text = text.lower()
                            if "too deep" in lower_text or "search depth" in lower_text:
                                logger.info(f"Rule34 API depth limit reached on page {page}. Treating as end of archive.")
                                return []
                            logger.warning(f"Rule34 non-JSON response on page {page}: {text[:100]}")
                            return None

                        if not isinstance(data, list):
                            return None
                        break
                else:
                    return None

                items = []
                for item in data:
                    remote_id = int(item.get("id", 0))
                    file_url = item.get("file_url")
                    if not remote_id or not file_url:
                        continue

                    # Extract extension
                    ext = file_url.split(".")[-1].split("?")[0].lower() if "." in file_url else ""
                    score = int(item.get("score") or 0)
                    tags_str = item.get("tags", "")

                    # Direct booru link to the post on Rule34
                    booru_post_url = f"https://rule34.xxx/index.php?page=post&s=view&id={remote_id}"

                    # Fast artist extraction without heavy network calls (full classification deferred to sender)
                    artists = [t[:-9] for t in tags_str.split() if t.endswith("_(artist)")]
                    characters = []

                    items.append(PostItem(
                        remote_id=remote_id,
                        file_url=file_url,
                        preview_url=item.get("preview_url"),
                        file_ext=ext,
                        file_size=0,
                        tags=tags_str,
                        score=score,
                        source_url=booru_post_url,
                        artists=artists,
                        characters=characters,
                        md5=item.get("md5", "")
                    ))
                return items
            except Exception as e:
                logger.error(f"Failed to fetch Rule34 page {page}: {e}")
                return None
