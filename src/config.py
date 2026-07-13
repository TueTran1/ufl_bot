"""src/config.py — typed settings loaded from .env"""

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()

# User-agent that matches the reference bot
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class Settings:
    telegram_token:    str
    gemini_api_key:    str
    secret_key:        str   # AES encryption key (same role as SECRET_KEY in reference)
    portal_url:        str
    scrape_interval:   int   # minutes
    webapp_port:       int
    webapp_host:       str
    webapp_public_url: str
    db_path:           str
    log_level:         str


def load_settings() -> Settings:
    missing = []

    def need(key: str) -> str:
        v = os.getenv(key, "").strip()
        if not v:
            missing.append(key)
        return v

    s = Settings(
        telegram_token    = need("TELEGRAM_BOT_TOKEN"),
        gemini_api_key    = os.getenv("GEMINI_API_KEY", "").strip(),  # optional — AI disabled if blank
        secret_key        = need("SECRET_KEY"),
        portal_url        = os.getenv("UFL_PORTAL_URL", "https://sinhvien.ufl.udn.vn").rstrip("/"),
        scrape_interval   = int(os.getenv("SCRAPE_INTERVAL_MINUTES", "30")),
        webapp_port       = int(os.getenv("WEBAPP_PORT", "8080")),
        webapp_host       = os.getenv("WEBAPP_HOST", "0.0.0.0"),
        webapp_public_url = os.getenv("WEBAPP_PUBLIC_URL", "http://localhost:8080"),
        db_path           = os.getenv("DB_PATH", "data/ufl.db"),
        log_level         = os.getenv("LOG_LEVEL", "INFO"),
    )

    if missing:
        raise EnvironmentError(
            f"Missing required env vars: {', '.join(missing)}\n"
            "Copy .env.example → .env and fill in the values."
        )
    return s
