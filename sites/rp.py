import asyncio
import aiohttp
import logging
import re
import xml.etree.ElementTree as ET
from typing import Optional
from .base import BaseScraper, PostItem
from .rx_classifier import classify_tags

logger = logging.getLogger(__name__)

class PahealScraper(BaseScraper):
    SITE_CODE = "rp"
    BASE_URL = "https://rule34.paheal.net/api/danbooru/find_posts"

    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 BooruDownloader/1.0",
            "Cookie": "ui-tnc-agreed=true"
        }

    async def fetch_branch(
        self,
        query_tags: str,
        page: int,
        limit: int = 100,
        min_id: Optional[int] = None,
        **kwargs,
    ) -> Optional[list[PostItem]]:
        # Paheal uses 1-based pagination (page=1, 2, 3...)
        page_num = max(1, page + 1)
        params = {
            "tags": query_tags.strip(),
            "limit": str(min(100, limit)),
            "page": str(page_num)
        }

        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(headers=self.headers, timeout=timeout) as session:
            try:
                async with session.get(self.BASE_URL, params=params) as response:
                    if response.status != 200:
                        logger.warning(f"Paheal API error {response.status} for page {page_num}")
                        return None

                    xml_data = await response.text()
                    try:
                        root = ET.fromstring(xml_data)
                    except ET.ParseError:
                        sanitized_xml = re.sub(r"&(?!amp;|lt;|gt;|apos;|quot;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", xml_data)
                        try:
                            root = ET.fromstring(sanitized_xml)
                        except ET.ParseError as pe:
                            logger.warning(f"Paheal XML parse error on page {page_num}: {pe}")
                            return None

                    posts = root.findall("post")
                    if not posts:
                        return []

                    items = []
                    for p in posts:
                        remote_id = int(p.get("id", 0))
                        file_url = p.get("file_url")
                        if not remote_id or not file_url:
                            continue

                        file_name = p.get("file_name", "")
                        clean_name = file_name.split("?")[0]
                        ext = clean_name.split(".")[-1].lower() if "." in clean_name else ""
                        if not ext and "format=" in file_name:
                            m = re.search(r"format=([a-zA-Z0-9]+)", file_name)
                            if m:
                                ext = m.group(1).lower()
                        if not ext:
                            ext = "jpg"

                        score = int(p.get("score") or 0)
                        tags_str = p.get("tags", "")
                        source_link = p.get("source") or ""

                        artists, characters = await classify_tags(session, "rp", tags_str, source_url=source_link)

                        booru_post_url = f"https://rule34.paheal.net/post/view/{remote_id}"

                        items.append(PostItem(
                            remote_id=remote_id,
                            file_url=file_url,
                            preview_url=p.get("preview_url"),
                            file_ext=ext,
                            file_size=0,
                            tags=tags_str,
                            score=score,
                            source_url=booru_post_url,
                            artists=artists,
                            characters=characters
                        ))
                    return items
            except Exception as e:
                logger.error(f"Failed to fetch Paheal page {page_num}: {e}")
                return None
