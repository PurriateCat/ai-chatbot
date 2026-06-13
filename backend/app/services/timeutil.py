import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..config import settings

_HHMM_RE = re.compile(r"(\d{1,2}):(\d{2})")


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


def to_local_hhmm(dt: datetime | None) -> str:
    """Format a stored (UTC) datetime as local 'HH:MM', or '' if None."""
    dt = as_utc(dt)
    if dt is None:
        return ""
    return dt.astimezone(get_tz()).strftime("%H:%M")


def parse_local_hhmm_to_utc(hhmm: str) -> datetime | None:
    """Interpret a local wall-clock 'HH:MM' as its next occurrence (today if
    still ahead, else tomorrow) and return it as an aware UTC datetime.

    Tolerant of surrounding text ('around 14:30', '14:30 ish'). Returns None if
    no valid time can be parsed."""
    m = _HHMM_RE.search(hhmm or "")
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    now = now_local()
    cand = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand <= now:
        cand += timedelta(days=1)
    return cand.astimezone(timezone.utc)


def as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
