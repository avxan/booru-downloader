"""
Blacklist filtering to protect the Telegram group and bot from bans and unwanted content.
Reads prohibited tags from blacklist.txt and optional .env parameters.
Strict exact tag matching only.
"""

import os
import logging
from datetime import datetime
from pathlib import Path
from config import BASE_DIR, BLACKLIST_LOG_PATH

logger = logging.getLogger(__name__)

BLACKLIST_FILE = BASE_DIR / "blacklist.txt"

def load_blacklist() -> set[str]:
    """Loads all forbidden tag words from blacklist.txt and environment."""
    forbidden = set()

    # Load from blacklist.txt
    if BLACKLIST_FILE.exists():
        with open(BLACKLIST_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip().lower()
                if line and not line.startswith("#"):
                    forbidden.add(line)

    # Optional extra tags from .env
    env_extra = os.getenv("EXTRA_BLACKLIST_TAGS", "")
    if env_extra:
        for tag in env_extra.split(","):
            tag = tag.strip().lower()
            if tag:
                forbidden.add(tag)

    return forbidden

# Cache loaded tags
FORBIDDEN_TAGS = load_blacklist()

def reload_blacklist():
    global FORBIDDEN_TAGS
    FORBIDDEN_TAGS = load_blacklist()

def get_blacklist_tags() -> list[str]:
    """Returns a sorted list of all active blacklist tags."""
    return sorted(list(FORBIDDEN_TAGS))

def add_to_blacklist(tags_input: str) -> list[str]:
    """
    Adds one or more tags (space- or comma-separated) to blacklist.txt and reloads in-memory cache.
    Returns list of newly added tags.
    """
    raw_tags = tags_input.replace(",", " ").split()
    added = []

    existing = load_blacklist()
    new_to_write = []

    for tag in raw_tags:
        clean = tag.strip().lower()
        if clean and clean not in existing:
            existing.add(clean)
            added.append(clean)
            new_to_write.append(clean)

    if new_to_write:
        with open(BLACKLIST_FILE, "a", encoding="utf-8") as f:
            for t in new_to_write:
                f.write(f"\n{t}")
        reload_blacklist()

    return added

def remove_from_blacklist(tag_to_remove: str) -> bool:
    """
    Removes a tag from blacklist.txt and reloads in-memory cache.
    Returns True if removed, False otherwise.
    """
    target = tag_to_remove.strip().lower()
    if not BLACKLIST_FILE.exists():
        return False

    with open(BLACKLIST_FILE, "r", encoding="utf-8") as f:
        lines = f.readlines()

    found = False
    new_lines = []
    for line in lines:
        stripped = line.strip().lower()
        if not stripped.startswith("#") and stripped == target:
            found = True
            continue
        new_lines.append(line)

    if found:
        with open(BLACKLIST_FILE, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
        reload_blacklist()
        return True

    return False

def is_blacklisted(tags_str: str) -> tuple[bool, str]:
    """
    Checks if a post's tags contain any forbidden words.
    Returns (is_blocked, matched_tag).
    Uses strict exact tag matching only.
    """
    if not tags_str:
        return False, ""
    
    tags_lower = tags_str.lower().split()
    for tag in tags_lower:
        if tag in FORBIDDEN_TAGS:
            return True, tag
                
    return False, ""

def log_blacklisted_post(
    site: str,
    remote_id: int,
    source_url: str,
    blocked_tag: str,
    topic_id: int = 0,
    timestamp: str = None
):
    """
    Appends an entry to BLACKLIST_LOG_PATH with format:
    [YYYY-MM-DD HH:MM:SS] [site #remote_id] Blacklisted by: 'tag' | Link: https://... | Topic: topic_id
    """
    ts = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    link = source_url or f"https://{site}.booru/#{remote_id}"
    topic_info = f" | Topic: {topic_id}" if topic_id else ""
    line = f"[{ts}] [{site.lower()} #{remote_id}] Blacklisted by: '{blocked_tag}' | Link: {link}{topic_info}\n"
    try:
        BLACKLIST_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(BLACKLIST_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        logger.error(f"Failed to write to blacklist log: {e}")
