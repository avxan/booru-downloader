import asyncio
import aiohttp
import logging
import socket
import struct
import urllib.parse
from typing import Optional
from .base import BaseScraper, PostItem

logger = logging.getLogger(__name__)

# Active Nozomi origin server IP (hosting j, w, v, g, qtn *.gold-usergeneratedcontent.net)
NOZOMI_BACKEND_IP = "23.237.164.106"

class NozomiResolver(aiohttp.DefaultResolver):
    """
    Custom DNS resolver for aiohttp that routes *.gold-usergeneratedcontent.net
    to the active origin IP, with fallback to public DNS if the static IP is unavailable.
    """
    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        if host.endswith(".gold-usergeneratedcontent.net"):
            records = [{
                "hostname": host,
                "host": NOZOMI_BACKEND_IP,
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": 0,
            }]
            try:
                public_recs = await super().resolve(host, port, family)
                for pr in public_recs:
                    if pr.get("host") != NOZOMI_BACKEND_IP:
                        records.append(pr)
            except Exception:
                pass
            return records
        return await super().resolve(host, port, family)


class NozomiScraper(BaseScraper):
    """
    Scraper for nozomi.la booru platform.
    Uses Nozomi binary .nozomi index files for instant ID lookups and
    asynchronous post JSON metadata fetching.
    """
    BASE_URL = "https://j.gold-usergeneratedcontent.net"

    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 BooruDownloader/1.0",
            "Referer": "https://nozomi.la/",
        }

    async def fetch_page(self, tags: str, page: int, limit: int = 100, **kwargs) -> list[PostItem]:
        """
        Fetch a page (0-indexed) of posts matching the given tags from Nozomi.la.
        Supports single tags, multi-tag AND (spaces), negation (-tag), and logical OR (|).
        """
        tags_raw = tags.strip()
        if "|" in tags_raw:
            clauses = [c.strip() for c in tags_raw.split("|") if c.strip()]
        else:
            clauses = [tags_raw] if tags_raw else []

        parsed_clauses: list[tuple[list[str], list[str]]] = []
        all_needed_tags: set[str] = set()

        for c in clauses:
            tokens = [t.strip().lower() for t in c.split() if t.strip()]
            pos = [t for t in tokens if not t.startswith("-") and t != "-"]
            neg = [t[1:] for t in tokens if t.startswith("-") and len(t) > 1]
            parsed_clauses.append((pos, neg))
            for t in pos:
                all_needed_tags.add(t)
            for t in neg:
                all_needed_tags.add(t)

        connector = aiohttp.TCPConnector(resolver=NozomiResolver())
        timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=20)

        async with aiohttp.ClientSession(connector=connector, headers=self.headers, timeout=timeout) as session:
            try:
                # 1. Single positive tag (or no tag) without OR/negation -> use Range request directly (lightning fast)
                if len(parsed_clauses) <= 1 and (not parsed_clauses or (len(parsed_clauses[0][0]) <= 1 and not parsed_clauses[0][1])):
                    pos_tag = parsed_clauses[0][0][0] if (parsed_clauses and parsed_clauses[0][0]) else None
                    if not pos_tag:
                        index_url = f"{self.BASE_URL}/index.nozomi"
                    else:
                        enc = urllib.parse.quote(pos_tag.replace("/", ""))
                        index_url = f"{self.BASE_URL}/nozomi/{enc}.nozomi"

                    start_byte = page * limit * 4
                    end_byte = start_byte + (limit * 4) - 1
                    range_headers = {
                        "Range": f"bytes={start_byte}-{end_byte}",
                        "Accept-Encoding": "identity"
                    }

                    async with session.get(index_url, headers=range_headers) as resp:
                        if resp.status not in (200, 206):
                            if resp.status != 404:
                                logger.warning(f"Nozomi tag index error {resp.status} for '{tags}'")
                            return []

                        raw = await resp.read()
                        count = len(raw) // 4
                        if count == 0:
                            return []
                        post_ids = list(struct.unpack(f">{count}I", raw))

                # 2. Multi-tag search or OR (|) clauses -> fetch index sets, intersect positives, subtract negatives, union clauses
                else:
                    tag_id_cache: dict[str, set[int]] = {}

                    async def fetch_tag_ids(tag_name: str) -> None:
                        enc = urllib.parse.quote(tag_name.replace("/", ""))
                        url = f"{self.BASE_URL}/nozomi/{enc}.nozomi"
                        try:
                            async with session.get(url, headers={"Accept-Encoding": "identity"}) as r:
                                if r.status in (200, 206):
                                    data = await r.read()
                                    cnt = len(data) // 4
                                    tag_id_cache[tag_name] = set(struct.unpack(f">{cnt}I", data))
                                    return
                        except Exception as e:
                            logger.warning(f"Error fetching Nozomi tag index for '{tag_name}': {e}")
                        tag_id_cache[tag_name] = set()

                    await asyncio.gather(*(fetch_tag_ids(t) for t in all_needed_tags))

                    total_result_ids: Optional[set[int]] = None

                    for pos, neg in parsed_clauses:
                        clause_ids: Optional[set[int]] = None
                        for pt in pos:
                            ids = tag_id_cache.get(pt, set())
                            if clause_ids is None:
                                clause_ids = set(ids)
                            else:
                                clause_ids.intersection_update(ids)

                        if clause_ids is None:
                            clause_ids = set()

                        for nt in neg:
                            clause_ids.difference_update(tag_id_cache.get(nt, set()))

                        if total_result_ids is None:
                            total_result_ids = set(clause_ids)
                        else:
                            total_result_ids.update(clause_ids)

                    if not total_result_ids:
                        return []

                    sorted_ids = sorted(total_result_ids, reverse=True)
                    slice_start = page * limit
                    slice_end = slice_start + limit
                    post_ids = sorted_ids[slice_start:slice_end]
                    del tag_id_cache
                    del total_result_ids
                    del sorted_ids
                    if not post_ids:
                        return []

                # 3. Fetch metadata JSON for each post concurrently
                sem = asyncio.Semaphore(15)

                async def fetch_post_json(pid: int) -> Optional[dict]:
                    async with sem:
                        spid = str(pid)
                        path = f"{spid[-1]}/{spid[-3:-1]}/{spid}" if len(spid) >= 3 else spid
                        post_url = f"{self.BASE_URL}/post/{path}.json"
                        try:
                            async with session.get(post_url) as r:
                                if r.status == 200:
                                    return await r.json(content_type=None)
                        except Exception as e:
                            logger.debug(f"Failed to fetch Nozomi post #{pid}: {e}")
                        return None

                post_records = await asyncio.gather(*(fetch_post_json(pid) for pid in post_ids))

                # 4. Convert JSON metadata into PostItem objects (supporting multi-image posts)
                items: list[PostItem] = []
                for data in post_records:
                    if not data:
                        continue

                    pid = data.get("postid")
                    if not pid:
                        continue

                    raw_images = data.get("imageurls", [])
                    if not raw_images and (data.get("dataid") or data.get("postid")):
                        raw_images = [{
                            "dataid": data.get("dataid"),
                            "type": data.get("type", "jpg"),
                            "is_video": data.get("is_video", False)
                        }]

                    valid_images = [img for img in raw_images if img.get("dataid") and len(img["dataid"]) >= 3]
                    if not valid_images:
                        continue

                    artists = [t.get("tag") for t in data.get("artist", []) if isinstance(t, dict) and t.get("tag")]
                    characters = [t.get("tag") for t in data.get("character", []) if isinstance(t, dict) and t.get("tag")]
                    copyrights = [t.get("tag") for t in data.get("copyright", []) if isinstance(t, dict) and t.get("tag")]
                    general = [t.get("tag") for t in data.get("general", []) if isinstance(t, dict) and t.get("tag")]

                    tags_str = " ".join(artists + characters + copyrights + general)
                    source_url = f"https://nozomi.la/post/{pid}.html"
                    total_parts = len(valid_images)

                    for part_idx, img in enumerate(valid_images):
                        dataid = img.get("dataid")
                        is_vid = bool(img.get("is_video") or data.get("is_video"))
                        mtype = (img.get("type") or data.get("type") or "jpg").lower()

                        if is_vid:
                            subdomain = "v"
                            ext = mtype
                        elif mtype == "gif":
                            subdomain = "g"
                            ext = "gif"
                        else:
                            subdomain = "w"
                            ext = "webp"

                        media_path = f"{dataid[-1]}/{dataid[-3:-1]}/{dataid}"
                        file_url = f"https://{subdomain}.gold-usergeneratedcontent.net/{media_path}.{ext}"
                        sample_type = (img.get("type") or data.get("type") or "jpg").lower()
                        preview_url = f"https://qtn.gold-usergeneratedcontent.net/{media_path}.{sample_type}.webp"

                        items.append(PostItem(
                            remote_id=int(pid),
                            file_url=file_url,
                            preview_url=preview_url,
                            file_ext=ext,
                            file_size=0,
                            tags=tags_str,
                            score=0,
                            source_url=source_url,
                            artists=artists,
                            characters=characters,
                            part_index=part_idx,
                            total_parts=total_parts
                        ))

                return items

            except Exception as e:
                logger.error(f"Error fetching Nozomi page {page} for tags '{tags}': {e}", exc_info=True)
                return None
