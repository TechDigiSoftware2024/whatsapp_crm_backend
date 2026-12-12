"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

# Load server/.env first, then fallback to repo-root .env.local so existing
# Next.js env vars (NEXT_PUBLIC_SUPABASE_URL, etc.) work seamlessly.
_SERVER_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _SERVER_DIR.parent
load_dotenv(_SERVER_DIR / ".env", override=False)
load_dotenv(_ROOT_DIR / ".env.local", override=False)
load_dotenv(_ROOT_DIR / ".env", override=False)


class Settings:
    def __init__(self) -> None:
        self.supabase_url: str = (
            os.getenv("SUPABASE_URL")
            or os.getenv("NEXT_PUBLIC_SUPABASE_URL")
            or ""
        ).strip()
        self.supabase_anon_key: str = (
            os.getenv("SUPABASE_ANON_KEY")
            or os.getenv("NEXT_PUBLIC_SUPABASE_ANON_KEY")
            or ""
        ).strip()
        self.supabase_service_role_key: str = (
            os.getenv("SUPABASE_SERVICE_ROLE_KEY") or ""
        ).strip()
        self.encryption_key: str = (os.getenv("ENCRYPTION_KEY") or "").strip()
        self.meta_app_secret: str = (os.getenv("META_APP_SECRET") or "").strip()
        self.meta_app_id: str = (os.getenv("META_APP_ID") or "").strip()
        self.automation_cron_secret: str = (
            os.getenv("AUTOMATION_CRON_SECRET") or ""
        ).strip()
        self.site_url: str = (
            os.getenv("SITE_URL")
            or os.getenv("NEXT_PUBLIC_SITE_URL")
            or "https://techdigicrm.in"
        ).strip().rstrip("/")
        self.marketing_upload_dir: str = (
            os.getenv("MARKETING_UPLOAD_DIR") or ""
        ).strip()
        self.marketing_upload_public_url: str = (
            os.getenv("MARKETING_UPLOAD_PUBLIC_URL") or ""
        ).strip()
        raw_origins = os.getenv(
            "CORS_ORIGINS",
            "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000",
        )
        self.cors_origins: list[str] = [
            o.strip() for o in raw_origins.split(",") if o.strip()
        ]
        if self.site_url and self.site_url not in self.cors_origins:
            self.cors_origins.append(self.site_url)
        # OpenAI / AI chatbot
        self.openai_api_key: str = (os.getenv("OPENAI_API_KEY") or "").strip()
        self.openai_model: str = (
            os.getenv("OPENAI_MODEL") or "gpt-4o-mini"
        ).strip()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
