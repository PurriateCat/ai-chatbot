from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..config import settings


def get_tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.timezone)
    except Exception:
        return ZoneInfo("UTC")


def now_local() -> datetime:
    return datetime.now(get_tz())


def time_of_day(dt: datetime) -> str:
    h = dt.hour
    if 5 <= h < 12:
        return "morning"
    if 12 <= h < 17:
        return "afternoon"
    if 17 <= h < 22:
        return "evening"
    return "night"


def format_now(dt: datetime | None = None) -> dict:
    dt = dt or now_local()
    return {
        "now_str": dt.strftime("%Y-%m-%d %H:%M"),
        "weekday": dt.strftime("%A"),
        "time_of_day": time_of_day(dt),
    }


def humanize_delta(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 90:
        return "less than a minute"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} minutes"
    hours = minutes // 60
    if hours < 24:
        rem = minutes % 60
        return f"{hours}h {rem}m" if rem else f"{hours} hours"
    days = hours // 24
    rem_h = hours % 24
    return f"{days}d {rem_h}h" if rem_h else f"{days} days"


def as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
