from .base import BaseScraper, PostItem
from .rx import Rule34Scraper
from .en import E621Scraper
from .rp import PahealScraper
from .nz import NozomiScraper
from .gb import GelbooruScraper

SCRAPERS: dict[str, BaseScraper] = {
    "rx": Rule34Scraper(),
    "en": E621Scraper(),
    "rp": PahealScraper(),
    "nz": NozomiScraper(),
    "gb": GelbooruScraper(),
}

def get_scraper(site_name: str) -> BaseScraper:
    site_key = site_name.lower().strip()
    if site_key not in SCRAPERS:
        raise ValueError(f"Unknown site '{site_name}'. Supported sites: {', '.join(SCRAPERS.keys())}")
    return SCRAPERS[site_key]
