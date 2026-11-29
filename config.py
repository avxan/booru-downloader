import os
import pathlib
import logging
from dotenv import load_dotenv, set_key

logger = logging.getLogger(__name__)

BASE_DIR = pathlib.Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
TMP_DIR = DATA_DIR / "tmp"
DB_PATH = DATA_DIR / "bot.db"
ENV_PATH = BASE_DIR / ".env"
BLACKLIST_LOG_PATH = DATA_DIR / "blacklist.log"

# Ensure directories exist
DATA_DIR.mkdir(parents=True, exist_ok=True)
TMP_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(ENV_PATH)

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
DEFAULT_CHAT_ID: int = int(os.getenv("CHAT_ID", "0") or 0)

_admins_raw = os.getenv("ADMIN_IDS", "").strip()
ADMIN_IDS: list[int] = [int(x.strip()) for x in _admins_raw.split(",") if x.strip().isdigit()]

SEND_INTERVAL_SECONDS: float = float(os.getenv("SEND_INTERVAL_SECONDS", "3.5"))
SCRAPE_INTERVAL_SECONDS: float = float(os.getenv("SCRAPE_INTERVAL_SECONDS", "2.0"))
POLL_INTERVAL_MINUTES: float = float(os.getenv("POLL_INTERVAL_MINUTES", "60.0"))
POLL_INTERVAL_SECONDS: float = POLL_INTERVAL_MINUTES * 60.0

# Telegram Bot API rejects uploads > 50,000,000 bytes (including multipart/thumbnail overhead) with HTTP 413
MAX_FILE_SIZE_BYTES: int = 49_000_000

RX_API_KEY: str = os.getenv("RX_API_KEY", "").strip()
RX_USER_ID: str = os.getenv("RX_USER_ID", "").strip()

EN_LOGIN: str = os.getenv("EN_LOGIN", "").strip()
EN_API_KEY: str = os.getenv("EN_API_KEY", "").strip()

GELBOORU_API_KEY: str = os.getenv("GELBOORU_API_KEY", "").strip()
GELBOORU_USER_ID: str = os.getenv("GELBOORU_USER_ID", "").strip()

def reload_config():
    """Reloads configuration from the .env file and updates module globals."""
    load_dotenv(ENV_PATH, override=True)
    global DEFAULT_CHAT_ID, ADMIN_IDS, SEND_INTERVAL_SECONDS
    global SCRAPE_INTERVAL_SECONDS, POLL_INTERVAL_MINUTES, POLL_INTERVAL_SECONDS
    global RX_API_KEY, RX_USER_ID, EN_LOGIN, EN_API_KEY
    global GELBOORU_API_KEY, GELBOORU_USER_ID

    DEFAULT_CHAT_ID = int(os.getenv("CHAT_ID", "0") or 0)
    admins_raw = os.getenv("ADMIN_IDS", "").strip()
    ADMIN_IDS = [int(x.strip()) for x in admins_raw.split(",") if x.strip().isdigit()]

    SEND_INTERVAL_SECONDS = float(os.getenv("SEND_INTERVAL_SECONDS", "3.5"))
    SCRAPE_INTERVAL_SECONDS = float(os.getenv("SCRAPE_INTERVAL_SECONDS", "2.0"))
    POLL_INTERVAL_MINUTES = float(os.getenv("POLL_INTERVAL_MINUTES", "60.0"))
    POLL_INTERVAL_SECONDS = POLL_INTERVAL_MINUTES * 60.0

    RX_API_KEY = os.getenv("RX_API_KEY", "").strip()
    RX_USER_ID = os.getenv("RX_USER_ID", "").strip()
    EN_LOGIN = os.getenv("EN_LOGIN", "").strip()
    EN_API_KEY = os.getenv("EN_API_KEY", "").strip()
    GELBOORU_API_KEY = os.getenv("GELBOORU_API_KEY", "").strip()
    GELBOORU_USER_ID = os.getenv("GELBOORU_USER_ID", "").strip()
    logger.info("Configuration reloaded successfully.")

def update_env_setting(key: str, value: str) -> bool:
    """
    Safely writes key=value to .env (excluding BOT_TOKEN)
    and reloads live configuration.
    """
    if key == "BOT_TOKEN":
        raise ValueError("BOT_TOKEN cannot be modified via settings.")

    try:
        quote = "always" if (key.endswith("_COOKIE") or any(c in value for c in " ,;=\"'") or value == "") else "never"
        set_key(str(ENV_PATH), key, value, quote_mode=quote)
        os.environ[key] = value
        reload_config()
        logger.info(f"Updated setting '{key}' to '{value}'")
        return True
    except Exception as e:
        logger.error(f"Failed to update setting '{key}': {e}")
        return False
