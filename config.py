"""Application configuration and timezone/datetime helpers for MedicineMate 2.0."""

import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))


class Config:
    """Central configuration loaded from environment variables."""

    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-medicinemate-2-change-in-production")
    DATABASE_PATH = os.environ.get(
        "DATABASE_PATH", os.path.join(BASE_DIR, "medicinemate.db")
    )
    AUDIO_DIR = os.path.join(BASE_DIR, "static", "audio")

    BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:5000").rstrip("/")
    TIMEZONE = os.environ.get("TIMEZONE", "Asia/Kolkata")
    DEFAULT_COUNTRY_CODE = os.environ.get("DEFAULT_COUNTRY_CODE", "+91")

    # Web Push VAPID settings
    VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    VAPID_CLAIMS_EMAIL = os.environ.get(
        "VAPID_CLAIMS_EMAIL", "mailto:caregiver@medicinemate.local"
    ).strip()

    # Optional Android SMS Gateway (capcom6/android-sms-gateway)
    SMSGATE_URL = os.environ.get("SMSGATE_URL", "").strip()
    SMSGATE_USERNAME = os.environ.get("SMSGATE_USERNAME", "").strip()
    SMSGATE_PASSWORD = os.environ.get("SMSGATE_PASSWORD", "").strip()

    # Cookie security defaults
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"

    # Phones linked through the caregiver QR stay signed in this long.
    PERMANENT_SESSION_LIFETIME = timedelta(days=30)
    # How long a caregiver "open on phone" QR code stays valid (single use).
    MOBILE_LINK_TTL_MINUTES = 60


def get_tz() -> ZoneInfo:
    """Return the configured ZoneInfo object, falling back to Asia/Kolkata."""
    try:
        return ZoneInfo(Config.TIMEZONE)
    except Exception:
        return ZoneInfo("Asia/Kolkata")


def now_local() -> datetime:
    """Return the current timezone-aware datetime in the configured timezone."""
    return datetime.now(get_tz())


def to_iso(dt: datetime | None) -> str | None:
    """Serialize a datetime to an ISO-8601 string in the configured timezone."""
    if dt is None:
        return None
    tz = get_tz()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz)
    return dt.isoformat(timespec="seconds")


def from_iso(value: str | None) -> datetime | None:
    """Parse an ISO-8601 string into a timezone-aware datetime."""
    if not value:
        return None
    tz = get_tz()
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    else:
        dt = dt.astimezone(tz)
    return dt


def format_dt_display(value: str | None) -> str:
    """Format an ISO timestamp string for friendly UI display."""
    dt = from_iso(value)
    if dt is None:
        return "-"
    return dt.strftime("%d %b %Y, %I:%M %p")


def format_time_12h(time_str: str | None) -> str:
    """Format HH:MM 24-hour string into 12-hour display like '08:00 AM'."""
    if not time_str:
        return "-"
    try:
        dt = datetime.strptime(time_str.strip(), "%H:%M")
        return dt.strftime("%I:%M %p").lstrip("0")
    except ValueError:
        return time_str


def combine_date_time(date_str: str, time_str: str) -> datetime:
    """Combine 'YYYY-MM-DD' and 'HH:MM' into a timezone-aware datetime."""
    dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
    return dt.replace(tzinfo=get_tz())


def minutes_ago_text(value: str | None) -> str:
    """Return a concise relative time string."""
    dt = from_iso(value)
    if dt is None:
        return "Never connected"
    diff = now_local() - dt
    secs = int(diff.total_seconds())
    if secs < 60:
        return "Just now"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    return f"{days}d ago"


def android_sms_configured() -> bool:
    """Return True if optional Android SMS Gateway credentials are configured."""
    return bool(
        Config.SMSGATE_URL and Config.SMSGATE_USERNAME and Config.SMSGATE_PASSWORD
    )


def web_push_configured() -> bool:
    """Return True if VAPID public and private keys are configured."""
    return bool(Config.VAPID_PUBLIC_KEY and Config.VAPID_PRIVATE_KEY)
