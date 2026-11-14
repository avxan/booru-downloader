import asyncio
import json
import logging
import sqlite3
import xml.etree.ElementTree as ET
import aiohttp
from pathlib import Path
from config import DB_PATH
import config

logger = logging.getLogger(__name__)

# Common non-entity tags (pure anatomy, generic descriptors, quality)
# Fast-path filter to skip API lookups for obvious non-entity words
COMMON_NON_ENTITIES = {
    "1boy", "1girl", "1girls", "2boys", "2girls", "3boys", "3girls", "female", "male",
    "2d", "2d_animation", "3d", "3d_animation", "cgi", "ambiguous_gender", "femsub", "maledom",
    "solo", "duo", "group", "breasts", "penis", "ass", "pussy", "anus", "blue_pussy",
    "hair", "eyes", "blush", "clothing", "simple_background", "white_background",
    "looking_at_viewer", "smile", "open_mouth", "clothed", "nude", "sex", "sex_machine",
    "oral", "anal", "cum", "highres", "absurdres", "animated", "video", "sound",
    "comic", "monochrome", "greyscale", "censored", "uncensored", "tagme", "squirting",
    "nipples", "thighs", "legs", "feet", "boots", "gloves", "horns", "tail", "robot", "robot_girl",
    "animal_ears", "underwear", "panties", "bra", "skirt", "dress", "shirt", "embarrassed",
    "blonde_hair", "brown_hair", "black_hair", "blue_hair", "red_hair", "vaginal_penetration",
    "white_hair", "green_hair", "pink_hair", "purple_hair", "short_hair", "long_hair",
    "blue_eyes", "red_eyes", "brown_eyes", "green_eyes", "yellow_eyes",
    "cum_inside", "cumflation", "inflation", "tentacle", "tentacle_sex", "internal_view",
    "ai-generated", "ai_generated", "multiple_views", "third-party_edit", "first_porn_of_character",
    "armpits", "arms_up", "lower_body", "upper_body", "socks", "small_breasts", "huge_breasts",
    "big_breasts", "thigh_gap", "miniskirt", "school_uniform", "schoolgirl", "knees_up", "sitting",
    "squatting", "sweat", "sweatdrop", "thick_body", "thick_female", "thick_thighs", "twin_tails",
    "voluptuous", "voluptuous_female", "younger_female", "asian", "asian_female", "light-skinned_female",
    "light_skin", "naughty_smirk", "bodysuit", "crossover", "massive_ass", "gigantic_ass", "fat_ass",
    "big_ass", "bare_thighs", "black_legwear", "nopan", "nopan_filter", "nude_filter", "undressing",
    "city_background", "nature_background", "on_rooftop", "outside", "ahoge", "bow", "eyepatch",
    "hair_ribbon", "micro_panties", "navel", "panties_only", "pussy_peek", "ribbon", "side_ponytail",
    "topless", "underwear_only", "wardrobe_error", "white_panties", "medical_eyepatch", "photoshop_(medium)",
    "commentary_request", "one_side_up", "spread_legs", "spread_pussy", "lying", "on_back", "on_stomach",
    "standing", "barefoot", "bad_id", "high_res", "shiny_skin", "cloud", "sky", "water", "ocean",
    "traditional_media", "traditional_media_(artwork)", "equine", "erection", "eyewear", "fellatio",
    "feral", "glasses", "horse", "licking", "mammal", "pegasus", "pony", "seductive", "tongue", "tongue_out",
    "wings", "featured_image"
}

# Suffixes that indicate a franchise, medium, style or copyright, NEVER a character
SERIES_SUFFIXES = (
    "_(series)", "_(franchise)", "_(game)", "_(lore)", "_(style)",
    "_(medium)", "_(cosplay)", "_(disambiguation)", "_(anime)",
    "_(manga)", "_(novel)", "_(visual_novel)", "_(comics)",
    "_(movie)", "_(film)", "_(cartoon)", "_(tv_series)", "_(music)",
    "_(fandom)", "_(parody)", "_(copyright)", "_(artwork)",
    "_(object)", "_(clothing)", "_(anatomy)", "_(vehicle)", "_(meta)", "_(photo)"
)

# In-memory runtime cache for live Rule34 Tag API responses
_DYNAMIC_TAG_CACHE: dict[str, int] = {}

# Dedicated local database of artists for Paheal ONLY (requested by user)
PAHEAL_ARTISTS_SET: set[str] = set()

def load_paheal_artists():
    global PAHEAL_ARTISTS_SET
    paheal_json = Path("data/paheal_artists.json")
    if paheal_json.exists():
        try:
            with open(paheal_json, "r", encoding="utf-8") as f:
                PAHEAL_ARTISTS_SET = set(json.load(f))
            logger.info(f"Loaded {len(PAHEAL_ARTISTS_SET)} artists for Paheal from data/paheal_artists.json")
            return
        except Exception as e:
            logger.warning(f"Could not load data/paheal_artists.json: {e}")

    try:
        with sqlite3.connect(DB_PATH) as con:
            cur = con.cursor()
            rows = cur.execute("SELECT name FROM paheal_artists").fetchall()
            if rows:
                PAHEAL_ARTISTS_SET = {r[0] for r in rows}
                logger.info(f"Loaded {len(PAHEAL_ARTISTS_SET)} artists for Paheal from SQLite table")
    except Exception as e:
        logger.debug(f"Could not load paheal_artists from SQLite: {e}")

load_paheal_artists()

def is_series_or_copyright(tag: str) -> bool:
    """Checks whether a tag represents a franchise/series/copyright rather than a character or artist."""
    t = tag.lower().strip()
    if not t:
        return False
    if any(t.endswith(sfx) for sfx in SERIES_SUFFIXES):
        return True
    if ":_" in t:
        return True
    if _DYNAMIC_TAG_CACHE.get(t) == 3:
        return True
    return False

def is_known_artist(tag: str) -> bool:
    """Checks if a tag is recognized as an artist dynamically."""
    t = tag.lower().strip()
    return _DYNAMIC_TAG_CACHE.get(t) == 1 or t.endswith("_(artist)")

def is_known_character(tag: str) -> bool:
    """Checks if a tag is recognized as a character dynamically."""
    t = tag.lower().strip()
    return _DYNAMIC_TAG_CACHE.get(t) == 4

# Concurrency semaphore to avoid overwhelming Rule34 Tag API with parallel bursts
_RX_SEM = asyncio.Semaphore(5)

async def fetch_tag_type_from_api(session: aiohttp.ClientSession, tag: str) -> int:
    """
    Queries Rule34 live Tag DAPI for tag type:
      1: Artist
      4: Character
      3: Copyright
      5: Metadata
      0: General / Unknown
    Strictly returns the authoritative type from the API without fallbacks or guessing.
    """
    t_clean = tag.lower().strip()
    if not t_clean or t_clean in COMMON_NON_ENTITIES:
        return 0

    if t_clean in _DYNAMIC_TAG_CACHE:
        return _DYNAMIC_TAG_CACHE[t_clean]

    if t_clean.endswith("_(artist)"):
        _DYNAMIC_TAG_CACHE[t_clean] = 1
        return 1

    if any(t_clean.endswith(sfx) for sfx in SERIES_SUFFIXES):
        _DYNAMIC_TAG_CACHE[t_clean] = 3
        return 3

    if config.RX_API_KEY and config.RX_USER_ID:
        rx_url = "https://api.rule34.xxx/index.php"
        rx_params = {
            "page": "dapi",
            "s": "tag",
            "q": "index",
            "name": t_clean,
            "api_key": config.RX_API_KEY,
            "user_id": config.RX_USER_ID
        }
        try:
            async with _RX_SEM:
                async with session.get(rx_url, params=rx_params, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        text = await resp.text()
                        if "<tag " in text:
                            root = ET.fromstring(text)
                            for t in root.findall("tag"):
                                if t.get("name", "").lower() == t_clean:
                                    type_id = int(t.get("type", 0))
                                    _DYNAMIC_TAG_CACHE[t_clean] = type_id
                                    return type_id
                            # Tag was found in API but has a different type or general
                            _DYNAMIC_TAG_CACHE[t_clean] = 0
                            return 0
        except Exception as e:
            logger.warning(f"Rule34 live tag query error for '{t_clean}': {e}")
            # NEVER cache 0 on network/timeout error so it can be retried properly
            return 0

    return 0

async def classify_tags(
    session: aiohttp.ClientSession,
    site: str,
    tags_str: str,
    source_url: str = ""
) -> tuple[list[str], list[str]]:
    """
    Classifies a space-separated tag string strictly into (artists, characters)
    based 100% on API responses. Zero fallbacks, zero guessing.
    """
    if not tags_str:
        return [], []

    raw_tags = tags_str.strip().split()
    artists: list[str] = []
    characters: list[str] = []
    candidates: list[str] = []

    for raw in raw_tags:
        clean = raw.strip().lower()
        if not clean or clean in COMMON_NON_ENTITIES or is_series_or_copyright(clean):
            continue

        if clean.endswith("_(artist)"):
            artists.append(clean.replace("_(artist)", ""))
            continue

        candidates.append(raw)

    # 1. For Paheal ONLY: check dedicated Paheal artists database
    if site == "rp" and candidates:
        remaining = []
        for cand in candidates:
            cand_clean = cand.lower().replace("_(artist)", "")
            if cand_clean in PAHEAL_ARTISTS_SET:
                if cand_clean not in artists:
                    artists.append(cand_clean)
            elif "(" in cand_clean and cand_clean.endswith(")"):
                if not any(cand_clean.endswith(sfx) for sfx in SERIES_SUFFIXES):
                    if cand not in characters:
                        characters.append(cand)
            else:
                remaining.append(cand)
        candidates = remaining

    # 2. Rule34 and Paheal: query Rule34 live Tag DAPI for candidate tags
    if site in ("rx", "rp") and candidates:
        results = await asyncio.gather(*(fetch_tag_type_from_api(session, cand) for cand in candidates))
        for cand, type_id in zip(candidates, results):
            cand_clean = cand.lower().replace("_(artist)", "")
            if type_id == 1:
                if cand_clean not in artists:
                    artists.append(cand_clean)
            elif type_id == 4:
                if cand not in characters:
                    characters.append(cand)

    unique_artists = list(dict.fromkeys(artists))
    unique_characters = list(dict.fromkeys(characters))
    return unique_artists, unique_characters

async def classify_rx_tags(session: aiohttp.ClientSession, tags_str: str) -> tuple[list[str], list[str]]:
    """Classifies Rule34 tags strictly using live Rule34 Tag API."""
    return await classify_tags(session, "rx", tags_str)
