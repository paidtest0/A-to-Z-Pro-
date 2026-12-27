import os


class Config:
    API_ID = int(os.environ.get("API_ID", "0"))
    API_HASH = os.environ.get("API_HASH", "")
    BOT_TOKEN = os.environ.get("BOT_TOKEN", "")

    # Optional: MongoDB URL for permanent user thumbnails & settings across Render restarts
    MONGO_URI = os.environ.get("MONGO_URI", "")

    # Optional: ImgBB API Key (free from api.imgbb.com)
    IMGBB_API_KEY = os.environ.get("IMGBB_API_KEY", "")

    # Optional: Comma-separated Telegram User IDs to make bot private (leave empty for public)
    _allowed = os.environ.get("ALLOWED_USERS", "").strip()
    ALLOWED_USERS = (
        {int(x.strip()) for x in _allowed.split(",") if x.strip().isdigit()}
        if _allowed
        else set()
    )

    OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
    PORT = int(os.environ.get("PORT", "8080"))

    DOWNLOAD_DIR = os.path.abspath("downloads")
    MAX_CONCURRENT_TASKS = int(os.environ.get("MAX_CONCURRENT_TASKS", "2"))
    MAX_MERGE_FILES = 10
    MAX_TG_SIZE = 2000 * 1024 * 1024  # ~2 GB safe MTProto limit
