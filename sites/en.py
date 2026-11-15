import aiohttp
import logging
from typing import Optional
import config
from .base import BaseScraper, PostItem

logger = logging.getLogger(__name__)

def format_en_query(tags: str) -> str:
    """Translates '|' delimiter into e621 native '~tag1 ~tag2' OR syntax."""
    tags = tags.strip()
    if "|" in tags:
        clauses = [c.strip() for c in tags.split("|") if c.strip()]
        if len(clauses) > 1:
            or_parts = []
            and_parts = []
            for c in clauses:
                tokens = c.split()
                for t in tokens:
                    if t.startswith("-") or ":" in t:
                        and_parts.append(t)
                    elif t.startswith("~"):
                        or_parts.append(t)
                    else:
                        or_parts.append(f"~{t}")
            all_parts = list(dict.fromkeys(or_parts + and_parts))
            return " ".join(all_parts)
    return tags

class E621Scraper(BaseScraper):
    BASE_URL = "https://e621.net/posts.json"

    def _get_headers_and_auth(self):
        username = config.EN_LOGIN or "TelegramBotUser"
        headers = {
            "User-Agent": f"BooruDownloaderTelegram/1.0 (by {username} on e621)"
        }
        auth = None
        if config.EN_LOGIN and config.EN_API_KEY:
            auth = aiohttp.BasicAuth(config.EN_LOGIN, config.EN_API_KEY)
        return headers, auth

    async def fetch_page(self, tags: str, page: int, limit: int = 100, **kwargs) -> list[PostItem]:
        # e621 pages are 1-based
        page_num = max(1, page + 1)
        if page_num > 750:
            logger.info(f"e621 search reached the 750 page limit for tags '{tags}'. Backfill complete.")
            return []

        query_tags = format_en_query(tags)
        params = {
            "tags": query_tags,
            "page": str(page_num),
            "limit": str(min(320, limit))
        }

        timeout = aiohttp.ClientTimeout(total=20)
        headers, auth = self._get_headers_and_auth()
        async with aiohttp.ClientSession(headers=headers, auth=auth, timeout=timeout) as session:
            try:
                async with session.get(self.BASE_URL, params=params) as response:
                    if response.status == 410:
                        logger.info(f"e621 search reached page limit (HTTP 410) for page {page_num}.")
                        return []
                    if response.status != 200:
                        logger.warning(f"e621 API error {response.status} for page {page_num}")
                        return None
                    
                    data = await response.json(content_type=None)
                    posts = data.get("posts", [])
                    if not posts:
                        return []

                    items = []
                    for item in posts:
                        remote_id = int(item.get("id", 0))
                        file_info = item.get("file", {})
                        file_url = file_info.get("url")
                        if not remote_id or not file_url:
                            continue

                        ext = file_info.get("ext", "").lower()
                        size = file_info.get("size", 0)
                        score = item.get("score", {}).get("total", 0)
                        
                        # Extract categories natively supported by e621
                        tags_dict = item.get("tags", {})
                        artists = tags_dict.get("artist", [])
                        characters = tags_dict.get("character", [])

                        all_tags = []
                        for cat in ("artist", "character", "species", "general", "copyright"):
                            all_tags.extend(tags_dict.get(cat, []))
                        tags_str = " ".join(all_tags)

                        # Direct booru link to the post on e621
                        booru_post_url = f"https://e621.net/posts/{remote_id}"

                        items.append(PostItem(
                            remote_id=remote_id,
                            file_url=file_url,
                            preview_url=item.get("preview", {}).get("url"),
                            file_ext=ext,
                            file_size=size,
                            tags=tags_str,
                            score=score,
                            source_url=booru_post_url,
                            artists=artists,
                            characters=characters,
                            md5=item.get("file", {}).get("md5", "")
                        ))
                    return items
            except Exception as e:
                logger.error(f"Failed to fetch e621 page {page_num}: {e}")
                return None
