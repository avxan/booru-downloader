from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional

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
    @abstractmethod
    async def fetch_page(self, tags: str, page: int, limit: int = 100, **kwargs) -> list[PostItem]:
        """Fetch a single page of results for given tags."""
        pass
