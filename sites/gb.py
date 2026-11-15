import asyncio
import aiohttp
import json
import logging
from .base import BaseScraper, PostItem
import config

logger = logging.getLogger(__name__)

class GelbooruScraper(BaseScraper):
    API_URL = "https://gelbooru.com/index.php?page=dapi&s=post&q=index&json=1"

    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 BooruDownloader/1.0",
            "Referer": "https://gelbooru.com/"
        }

    async def fetch_page(self, tags: str, page: int, limit: int = 100, min_id: int | None = None, **kwargs) -> list[PostItem] | None:
        # Gelbooru strictly requires API credentials; anonymous access is disabled by Gelbooru
        if not (config.GELBOORU_API_KEY and config.GELBOORU_USER_ID):
            logger.warning(
                "Gelbooru requires GELBOORU_API_KEY and GELBOORU_USER_ID configured in .env. "
                "Skipping Gelbooru requests until API credentials are provided."
            )
            return None

        # Handle logical OR (|) across multiple tag sets
        if "|" in tags:
            clauses = [c.strip() for c in tags.split("|") if c.strip()]
            if len(clauses) > 1:
                results = await asyncio.gather(*(self.fetch_page(c, page, limit, min_id=min_id, **kwargs) for c in clauses))
                valid_results = [r for r in results if r is not None]
                if not valid_results and any(r is None for r in results):
                    return None
                merged: dict[int, PostItem] = {}
                for r in valid_results:
                    for item in r:
                        merged[item.remote_id] = item
                sorted_items = sorted(merged.values(), key=lambda x: x.remote_id, reverse=True)
                return sorted_items[:limit]

        query_tags = tags.strip()
        effective_pid = page

        # If min_id is provided, use ID-based cursor pagination (id:<min_id) at pid=0.
        # This completely bypasses Gelbooru's 1000-post offset limit (pid 24) and insertion drift.
        if min_id is not None and "id:<" not in query_tags:
            query_tags = f"{query_tags} id:<{min_id}"
            effective_pid = 0

        params = {
            "api_key": config.GELBOORU_API_KEY,
            "user_id": config.GELBOORU_USER_ID,
            "tags": query_tags,
            "pid": str(effective_pid),
            "limit": str(limit)
        }
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(headers=self.headers, timeout=timeout) as session:
            try:
                async with session.get(self.API_URL, params=params) as resp:
                    if resp.status == 200:
                        text = await resp.text()
                        if not text.strip() or text.strip() in ("[]", "{}"):
                            return []

                        try:
                            data = json.loads(text)
                        except Exception as json_err:
                            if "<posts count=\"0\"" in text or "Too deep" in text or not text.strip():
                                return []
                            logger.warning(f"Gelbooru JSON parse error on page {page} ({json_err}): {text[:100]}")
                            return []

                        post_data = data.get("post", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
                        if isinstance(post_data, dict):
                            post_data = [post_data]
                        if not post_data:
                            return []

                        items = []
                        for item in post_data:
                            remote_id = int(item.get("id", 0))
                            file_url = item.get("file_url")
                            if not remote_id or not file_url:
                                continue
                            ext = file_url.split(".")[-1].split("?")[0].lower() if "." in file_url else "jpg"
                            tags_str = item.get("tags", "")
                            score = int(item.get("score") or 0)
                            items.append(PostItem(
                                remote_id=remote_id,
                                file_url=file_url,
                                preview_url=item.get("preview_url"),
                                file_ext=ext,
                                file_size=0,
                                tags=tags_str,
                                score=score,
                                source_url=f"https://gelbooru.com/index.php?page=post&s=view&id={remote_id}",
                                artists=[],
                                characters=[],
                                md5=item.get("md5", "")
                            ))
                        return items
                    elif resp.status in (401, 403):
                        logger.warning(f"Gelbooru DAPI authentication failed (HTTP {resp.status}). Check GELBOORU_API_KEY and GELBOORU_USER_ID.")
                        return None
                    else:
                        logger.warning(f"Gelbooru DAPI returned unexpected HTTP {resp.status}")
                        return None
            except Exception as e:
                logger.error(f"Gelbooru DAPI network error: {e}")
                return None
