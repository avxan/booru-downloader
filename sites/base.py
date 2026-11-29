import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional
from .query_parser import compile_query_for_site


@dataclass
class PostItem:
    remote_id: int
    file_url: str
    preview_url: Optional[str]
    file_ext: str
    file_size: int
    tags: str
    score: int
    source_url: Optional[str]
    artists: list[str] = field(default_factory=list)
    characters: list[str] = field(default_factory=list)
    part_index: int = 0
    total_parts: int = 1
    md5: str = ""


class BaseScraper(ABC):
    SITE_CODE: str = ""

    @abstractmethod
    async def fetch_branch(
        self,
        query_tags: str,
        page: int,
        limit: int = 100,
        min_id: Optional[int] = None,
        **kwargs,
    ) -> Optional[list[PostItem]]:
        """Fetch a single page for one flat AND/NOT branch query."""
        pass

    async def fetch_page(
        self,
        tags: str,
        page: int,
        limit: int = 100,
        min_id: Optional[int] = None,
        **kwargs,
    ) -> Optional[list[PostItem]]:
        """
        Compiles a unified boolean query into flat branches for this site and merges results
        across all branches without silently dropping items when limit == 100.
        """
        branches = compile_query_for_site(tags, self.SITE_CODE)
        if len(branches) == 1:
            return await self.fetch_branch(branches[0], page, limit=limit, min_id=min_id, **kwargs)

        # Fetch OR branches sequentially with a short delay to avoid burst 429 rate limits
        results: list[Optional[list[PostItem]]] = []
        for idx, branch in enumerate(branches):
            if idx > 0:
                await asyncio.sleep(0.5)
            results.append(await self.fetch_branch(branch, page, limit=limit, min_id=min_id, **kwargs))

        valid_results = [r for r in results if r is not None]
        if not valid_results and any(r is None for r in results):
            return None

        merged: dict[tuple[int, int], PostItem] = {}
        for batch in valid_results:
            for item in batch:
                merged[(item.remote_id, item.part_index)] = item

        sorted_items = sorted(merged.values(), key=lambda x: (x.remote_id, -x.part_index), reverse=True)
        return sorted_items[:limit] if limit < 100 else sorted_items
