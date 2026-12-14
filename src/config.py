"""Application and client profile configuration loaded from .env and config/client_profile.json."""

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CLIENT_PROFILE_PATH = PROJECT_ROOT / "config" / "client_profile.json"

DEFAULT_FALLBACK_TOPIC = "Daily page update and audience engagement"

WEEKDAY_NAMES = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


@dataclass(frozen=True)
class ClientProfile:
    """Per-client page profile, business context, and 7-day topic schedule."""

    page_name: str
    language: str
    timezone: str
    post_time: str
    business_context: str
    weekly_topics: dict[str, str]

    def get_topic_for_today(self) -> tuple[str, str]:
        """Return (weekday_name, topic) for the current day in the client's timezone."""
        tz = ZoneInfo(self.timezone)
        day_name = WEEKDAY_NAMES[datetime.now(tz).weekday()]
        topic = (self.weekly_topics.get(day_name) or "").strip()
        if not topic:
            topic = next(
                (
                    v.strip()
                    for v in self.weekly_topics.values()
                    if isinstance(v, str) and v.strip()
                ),
                "",
            )
        if not topic:
            topic = self.business_context.strip() or DEFAULT_FALLBACK_TOPIC
        return day_name, topic


@dataclass(frozen=True)
class Settings:
    """Centralized settings for Gemini AI, Facebook Graph API, and server security."""

    gemini_api_key: str
    gemini_model: str
    fb_page_id: str
    fb_page_access_token: str
    fb_verify_token: str
    fb_app_secret: str
    post_schedule_cron: str
    timezone: str
    port: int
    admin_api_key: str


def get_settings() -> Settings:
    """Load and validate environment variables."""
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "").strip() or "gemini-3.5-flash-lite",
        fb_page_id=os.getenv("FB_PAGE_ID", "").strip(),
        fb_page_access_token=os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip(),
        fb_verify_token=os.getenv("FB_VERIFY_TOKEN", "").strip(),
        fb_app_secret=os.getenv("FB_APP_SECRET", "").strip(),
        post_schedule_cron=os.getenv("POST_SCHEDULE_CRON", "").strip() or "0 18 * * *",
        timezone=os.getenv("TIMEZONE", "").strip() or "Asia/Dhaka",
        port=int(os.getenv("PORT", "").strip() or "8000"),
        admin_api_key=os.getenv("ADMIN_API_KEY", "").strip(),
    )


def get_client_profile(path: Path = DEFAULT_CLIENT_PROFILE_PATH) -> ClientProfile:
    """Load the client profile and 7-day topics from JSON."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return ClientProfile(
        page_name=data["page_name"],
        language=data.get("language", "Bengali"),
        timezone=data.get("timezone", "Asia/Dhaka"),
        post_time=data.get("post_time", "18:00"),
        business_context=data.get("business_context", ""),
        weekly_topics=data.get("weekly_topics") or {},
    )
